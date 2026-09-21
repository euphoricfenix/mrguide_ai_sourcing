<?php

namespace App\Support;

/**
 * AI search scoring, a 1:1 port of search_db.py (terms / location / score / rank / facets).
 * Plain PHP with no Laravel dependency, so tests/Unit/VendorMatchTest.php runs without booting the app.
 *
 * Vendor row:  ['role', 'city', 'lat', 'lon', 'products', ...anything the view needs]
 * Requirement: ['product', 'search_type', 'city', 'gps' => [lat, lon], 'role', 'type']
 */
class VendorMatch
{
    // B2B AI Features Guide, Step 5, limited to what is computable today. MOQ / grade /
    // delivery / trust / response score 0 until vendors declare them at onboarding.
    const WEIGHTS = ['product' => 40, 'type' => 10, 'role' => 10, 'location' => 10];

    // The radii the old GPS filter used. Now they only set what counts as "near".
    const RADIUS_KM = ['products_services' => 200, 'company' => 50];

    // vendors.city is free text: "DELHI", "Bawana, Delhi", "GAUTAM BUDDHA NAGAR" (= Noida).
    // ponytail: alias list; the fix upstream is saving a normalised city from the pincode.
    const CITY_ALIASES = ['new delhi' => 'delhi', 'gautam buddha nagar' => 'noida', 'gurgaon' => 'gurugram'];

    const UNKNOWN = '⚠ location not listed';

    const STOP = ['with', 'and', 'for', 'the', 'machine', 'machines', 'products', 'product',
                  'industrial', 'equipment', 'system', 'systems'];

    /** "PVC film!" -> ['pvc', 'film']. Letters/digits only, so safe inside LIKE '%...%'. */
    public static function terms(string $q): array
    {
        return preg_split('/[^\p{L}\p{N}]+/u', mb_strtolower($q), -1, PREG_SPLIT_NO_EMPTY);
    }

    /**
     * Either city name contains the other as whole words, ignoring case and aliases:
     * "New Delhi" ~ "Bawana, Delhi", but "Rewa" is not "Rewari".
     */
    public static function sameCity(string $a, string $b): bool
    {
        [$a, $b] = array_map(fn ($c) => strtr(mb_strtolower(trim($c)), self::CITY_ALIASES), [$a, $b]);
        $within = fn ($x, $y) => (bool) preg_match('/\b' . preg_quote($y, '/') . '\b/u', $x);
        return $a !== '' && $b !== '' && ($within($a, $b) || $within($b, $a));
    }

    /** Great-circle km, the same formula as the old 6371 * ACOS(...) filter. */
    public static function km(array $a, array $b): float
    {
        [$la1, $lo1, $la2, $lo2] = array_map('deg2rad', [$a[0], $a[1], $b[0], $b[1]]);
        $c = cos($la1) * cos($la2) * cos($lo2 - $lo1) + sin($la1) * sin($la2);
        return 6371 * acos(max(-1.0, min(1.0, $c)));
    }

    /**
     * The old search DROPPED vendors outside the selected city or GPS radius. Here they are scored:
     * in the city or radius = full, a near miss = half, far = 0, and all of them stay listed.
     */
    public static function location(array $req, array $v): array
    {
        $full = self::WEIGHTS['location'];
        $radius = self::RADIUS_KM[$req['search_type'] ?? 'products_services'];
        $city = $req['city'] ?? null;
        $gps = $req['gps'] ?? null;
        $d = $gps && is_numeric($v['lat']) && is_numeric($v['lon'])
            ? self::km($gps, [(float) $v['lat'], (float) $v['lon']]) : null;

        if ($city) {
            if (self::sameCity((string) $v['city'], $city)) {
                return [$full, "✓ in {$v['city']}"];
            }
            $near = $d !== null && $d <= $radius;
            return [$near ? intdiv($full, 2) : 0, '⚠ in ' . ($v['city'] ?: 'unknown city') . ", not {$city}"];
        }
        if ($d === null) {
            return [intdiv($full, 2), self::UNKNOWN];  // the old filter kept these; neutral
        }
        $pts = $d <= $radius ? $full : ($d <= 2 * $radius ? intdiv($full, 2) : 0);
        return [$pts, ($pts === $full ? '✓ ' : '⚠ ') . round($d) . ' km away'];
    }

    /**
     * [criterion => [points, reason]] for each criterion the buyer gave (Steps 5 and 6).
     * A miss scores 0, but the vendor is NOT dropped. It ranks lower, and the reason says why.
     */
    public static function score(array $v, array $req): array
    {
        $w = self::WEIGHTS;
        $s = ['product' => [$w['product'], "✓ {$req['product']}"]];  // it matched the search
        if (!empty($req['type'])) {
            $s['type'] = stripos((string) $v['products'], $req['type']) !== false
                ? [$w['type'], "✓ {$req['type']}"] : [0, "⚠ no '{$req['type']}' listed"];
        }
        if (!empty($req['role'])) {  // contains, so "Manufacturer & Supplier" matches both
            $role = $v['role'] ?: 'Company type not listed';
            $s['role'] = stripos((string) $v['role'], $req['role']) !== false
                ? [$w['role'], "✓ {$role}"] : [0, "⚠ {$role} (you wanted {$req['role']})"];
        }
        if (!empty($req['city']) || !empty($req['gps'])) {
            $s['location'] = self::location($req, $v);
        }
        return $s;
    }

    /**
     * [['pct', 'score', 'row']], closest fit first, with input order breaking ties (PHP 8 sort
     * is stable). pct is measured against the criteria the buyer gave, so a "100% match" stays
     * honest while MOQ / grade / trust are unscored.
     */
    public static function rank(array $rows, array $req): array
    {
        $out = [];
        foreach ($rows as $v) {
            $s = self::score($v, $req);
            $got = array_sum(array_column($s, 0));
            $max = array_sum(array_intersect_key(self::WEIGHTS, $s));
            $out[] = ['pct' => (int) round(100 * $got / $max), 'score' => $s, 'row' => $v];
        }
        usort($out, fn ($a, $b) => $b['pct'] <=> $a['pct']);
        return $out;
    }

    /** Matches outside the buyer's area, the ones the old filter hid. Unknown locations don't count. */
    public static function outside(array $matches): int
    {
        return count(array_filter($matches, fn ($m) => isset($m['score']['location'])
            && $m['score']['location'][0] < self::WEIGHTS['location']
            && $m['score']['location'][1] !== self::UNKNOWN));
    }

    /** [[role, count]]. Always offers Manufacturer + Supplier, so a buyer can prefer one we have 0 of. */
    public static function roleMenu(array $rows): array
    {
        $roles = array_unique(array_merge(['Manufacturer', 'Supplier'], array_filter(array_column($rows, 'role'))));
        return array_map(fn ($r) => [$r, count(array_filter($rows,
            fn ($v) => stripos((string) $v['role'], $r) !== false))], array_values($roles));
    }

    /** [token => vendors]: product words held by some vendors but not all, so each one splits the set. */
    public static function typeOptions(array $rows): array
    {
        $count = [];
        foreach ($rows as $v) {
            foreach (self::tokens((string) $v['products']) as $t) {
                $count[$t] = ($count[$t] ?? 0) + 1;
            }
        }
        $n = count($rows);
        $count = array_filter($count, fn ($k) => $k >= 2 && $k < $n);
        arsort($count);
        return array_slice($count, 0, 5, true);
    }

    /** "Hand Gloves, Safety Masks" -> ['hand', 'gloves', 'safety', 'masks'] (facets.subtype_tokens). */
    public static function tokens(string $products): array
    {
        preg_match_all('/[a-z]+/', strtolower($products), $m);
        return array_values(array_unique(array_filter($m[0],
            fn ($w) => strlen($w) > 3 && !in_array($w, self::STOP, true))));
    }
}
