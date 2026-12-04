<?php

namespace Tests\Feature;

use App\Models\Product;
use App\Models\Service;
use App\Models\Vendor;
use App\Support\VendorMatch;
use Illuminate\Database\Eloquent\Collection as EloquentCollection;
use Illuminate\Support\Facades\DB;
use Tests\TestCase;

/**
 * HomeSearchResult + the ai-match-report partial, end to end. Runs against a database loaded
 * with real data (the live dump), so no RefreshDatabase: it only reads. Checks are invariants
 * (never drops, ordering, escaping) plus a sweep that searches every product/service by its
 * own name and keywords. Run: php artisan test --filter HomeSearchTest
 */
class HomeSearchTest extends TestCase
{
    const DELHI_GPS = ['user_lat' => 28.6139, 'user_lon' => 77.2090];

    private function search(array $params, array $session = [])
    {
        return $this->withSession($session)
            ->get('/search?' . http_build_query($params + ['search_type' => 'products_services']));
    }

    /** Invariants every successful search must hold. */
    private function assertContract($res): void
    {
        $res->assertOk();
        foreach (['products', 'services', 'companies'] as $list) {
            $this->assertInstanceOf(\Illuminate\Support\Collection::class, $res->viewData($list), $list);
        }
        $matches = $res->viewData('matches');
        $pcts = array_column($matches, 'pct');
        $sorted = $pcts;
        rsort($sorted);
        $this->assertSame($sorted, $pcts, 'matches closest first');
        foreach ($pcts as $p) {
            $this->assertTrue($p >= 0 && $p <= 100);
        }
        $ids = array_map(fn ($m) => $m['row']['vendor']->id, $matches);
        $this->assertSame(count($ids), count(array_unique($ids)), 'one match per vendor');

        // the existing lists follow the same order as the matches
        $rank = array_flip($ids);
        foreach (['products', 'services'] as $list) {
            $order = $res->viewData($list)->map(fn ($i) => $rank[$i->vendor->id])->all();
            $s = $order;
            sort($s);
            $this->assertSame($s, $order, "$list sorted by vendor rank");
        }
        foreach ($res->viewData('refine')['type'] ?? [] as $token => $n) {
            $this->assertTrue($n >= 2 && $n < count($matches), "type '$token' splits the set");
        }
    }

    public function test_blank_or_symbol_only_query_redirects()
    {
        foreach (['', '   ', '%', '_', '%%__', '!!!', '—'] as $q) {
            $this->from('/')->search(['query' => $q])->assertRedirect('/');
        }
        $this->from('/')->get('/search')->assertRedirect('/');
    }

    public function test_every_word_in_any_order()
    {
        $plastic = $this->search(['query' => 'plastic machine']);
        $this->assertContract($plastic);
        $this->assertGreaterThan(0, $plastic->viewData('products')->count(), 'phrase LIKE found 0 here');
        foreach ($plastic->viewData('products') as $p) {
            $text = mb_strtolower($p->name . ' ' . $p->meta_keyword);
            $this->assertStringContainsString('plastic', $text);
            $this->assertStringContainsString('machine', $text);
        }
        $flipped = $this->search(['query' => 'MACHINE   plastic']);
        $this->assertEqualsCanonicalizing(
            $plastic->viewData('products')->pluck('id')->all(),
            $flipped->viewData('products')->pluck('id')->all()
        );
    }

    public function test_city_scores_but_never_filters()
    {
        $all = $this->search(['query' => 'industrial']);
        $delhi = $this->search(['query' => 'industrial'], ['selected_city' => 'New Delhi']);
        $this->assertContract($delhi);
        $this->assertSame($all->viewData('products')->count(), $delhi->viewData('products')->count());

        $seenOutside = false;
        foreach ($delhi->viewData('matches') as $m) {
            $inCity = VendorMatch::sameCity((string) $m['row']['city'], 'New Delhi');
            $seenOutside = $seenOutside || !$inCity;
            $this->assertSame($inCity ? 100 : 80, $m['pct'], $m['row']['vendor']->company_name . ' / ' . $m['row']['city']);
        }
        $this->assertTrue($seenOutside, 'the old filter would have hidden some of these');
        $delhi->assertSee('Outside your area: ' . VendorMatch::outside($delhi->viewData('matches')));
    }

    public function test_delivery_city_overrides_session_and_drops_gps()
    {
        // deliver to the city of a vendor the Delhi buyer would otherwise see last
        $session = ['selected_city' => 'Delhi'] + self::DELHI_GPS;
        $base = $this->search(['query' => 'industrial'], $session)->viewData('matches');
        $away = end($base)['row']['city'];
        $this->assertFalse(VendorMatch::sameCity($away, 'Delhi'), 'live data has a non-Delhi industrial vendor');

        $res = $this->search(['query' => 'industrial', 'delivery_city' => $away], $session);
        $this->assertContract($res);
        $req = $res->viewData('req');
        $this->assertSame($away, $req['city']);
        $this->assertArrayNotHasKey('gps', $req, 'GPS is where the buyer is, not the delivery city');

        $there = array_filter($res->viewData('matches'), fn ($m) => VendorMatch::sameCity((string) $m['row']['city'], $away));
        $this->assertNotEmpty($there);
        $this->assertSame(array_keys($there), range(0, count($there) - 1), "$away vendors ranked first");
        $res->assertSee('value="' . e($away) . '"', false);
    }

    public function test_same_delivery_city_keeps_gps()
    {
        $res = $this->search(['query' => 'machine', 'delivery_city' => 'new delhi'],
                             ['selected_city' => 'New Delhi'] + self::DELHI_GPS);
        $this->assertSame([28.6139, 77.2090], $res->viewData('req')['gps']);
    }

    public function test_blank_delivery_city_falls_back_to_session()
    {
        $res = $this->search(['query' => 'machine', 'delivery_city' => '  '], ['selected_city' => 'Delhi']);
        $this->assertSame('Delhi', $res->viewData('req')['city']);
    }

    public function test_gps_only()
    {
        $res = $this->search(['query' => 'machine'], self::DELHI_GPS);
        $this->assertContract($res);
        foreach ($res->viewData('matches') as $m) {
            $why = $m['score']['location'][1];
            if (is_numeric($m['row']['lat']) && is_numeric($m['row']['lon'])) {
                $this->assertMatchesRegularExpression('/^(✓|⚠) \d+ km away$/', $why);
            } else {
                $this->assertSame('⚠ location not listed', $why);
            }
        }
    }

    public function test_no_location_means_no_location_criterion()
    {
        $res = $this->search(['query' => 'machine']);
        foreach ($res->viewData('matches') as $m) {
            $this->assertSame(['product'], array_keys($m['score']));
            $this->assertSame(100, $m['pct']);
        }
    }

    public function test_product_type_ranks_matching_vendors_first()
    {
        foreach (['industrial', 'plastic', 'packaging', 'supplier'] as $q) {
            if ($options = $this->search(['query' => $q])->viewData('refine')['type']) {
                break;
            }
        }
        $this->assertNotEmpty($options, 'some broad live query should offer type options');
        $token = array_key_first($options);

        $res = $this->search(['query' => $q, 'product_type' => $token]);
        $this->assertContract($res);
        $hits = array_map(fn ($m) => $m['score']['type'][0] > 0, $res->viewData('matches'));
        $this->assertSame($options[$token], count(array_filter($hits)));
        $this->assertSame(array_values(array_filter($hits)), array_slice($hits, 0, $options[$token]), 'type matches first');
    }

    public function test_role_param_is_ignored_until_vendors_have_a_role()
    {
        $res = $this->search(['query' => 'machine', 'role' => 'Manufacturer']);
        $this->assertArrayNotHasKey('role', $res->viewData('req'));
        $res->assertDontSee('you wanted');
        $res->assertDontSee('Manufacturer or supplier');
    }

    public function test_company_search()
    {
        $res = $this->search(['query' => 'ltd pvt', 'search_type' => 'company']);
        $this->assertContract($res);
        $companies = $res->viewData('companies');
        $this->assertInstanceOf(EloquentCollection::class, $companies);
        $this->assertNotEmpty($companies);
        foreach ($companies as $v) {
            $name = mb_strtolower($v->company_name);
            $this->assertTrue(str_contains($name, 'ltd') && str_contains($name, 'pvt'), $v->company_name);
            $this->assertNotContains($v->sub_cat_child_id, [null, '', '[]'], 'needs a category, as before');
        }
        $this->assertNull($res->viewData('refine')['type'] ?? null, 'no product questions for a company lookup');
        $res->assertDontSee('name="delivery_city"', false);
    }

    public function test_company_search_excludes_uncategorised_vendors()
    {
        $bare = Vendor::whereNull('sub_cat_child_id')->orWhereIn('sub_cat_child_id', ['', '[]'])->get();
        $this->assertNotEmpty($bare, 'live data has vendors without a category');
        foreach ($bare as $v) {
            $ids = $this->search(['query' => $v->company_name, 'search_type' => 'company'])->viewData('companies')->pluck('id');
            $this->assertNotContains($v->id, $ids->all(), $v->company_name);
        }
    }

    public function test_unknown_search_type_renders_empty()
    {
        $res = $this->search(['query' => 'machine', 'search_type' => 'bogus']);
        $res->assertOk();
        $this->assertSame([], $res->viewData('matches'));
        $res->assertDontSee('ai-match-report');
    }

    public function test_no_results()
    {
        $res = $this->search(['query' => 'zzqxv']);
        $res->assertOk();
        $this->assertSame([], $res->viewData('matches'));
        $res->assertDontSee('ai-match-report');
    }

    public function test_user_input_is_escaped()
    {
        $xss = '<img src=x onerror=alert(1)>';
        $res = $this->search(['query' => 'machine', 'product_type' => $xss, 'delivery_city' => $xss]);
        $res->assertOk();
        $this->assertStringNotContainsString($xss, $res->getContent());
        $res->assertSee(e($xss), false);
    }

    public function test_hostile_and_odd_queries_do_not_break()
    {
        $vendors = Vendor::count();
        foreach (["' OR 1=1 --", '100%', 'a_b', '"; DROP TABLE vendors; --', 'पीवीसी फिल्म', 'ÉCROU',
                  str_repeat('machine ', 200), "machine\0", 'machine%20film'] as $q) {
            $res = $this->search(['query' => $q]);
            $this->assertContains($res->status(), [200, 302], $q);
            if ($res->status() === 200) {
                $this->assertContract($res);
            }
        }
        $this->assertSame($vendors, Vendor::count(), 'no query touched the data');
    }

    public function test_refine_form()
    {
        $res = $this->search(['query' => 'machine'], ['selected_city' => 'Delhi']);
        $html = $res->getContent();
        $this->assertStringContainsString('<form method="GET" action="' . url('/search') . '"', $html);
        $this->assertStringContainsString('name="query" value="machine"', $html);
        $this->assertStringContainsString('name="delivery_city" list="ai-cities" placeholder="Delivery city" value="Delhi"', $html);
        $this->assertSame(DB::table('cities')->distinct()->count('name'), substr_count($html, '<option value="') - count($res->viewData('refine')['type']));
        $this->assertSame(count($res->viewData('refine')['type']) >= 2, str_contains($html, 'name="product_type"'));
        $this->assertLessThanOrEqual(5, substr_count($html, 'class="ai-match"'), 'top 5 only');
    }

    /** Every live product/service, searched by its own name and by each of its keywords. */
    public function test_live_data_sweep()
    {
        $checked = 0;
        $items = Product::with('vendor')->get()->concat(Service::with('vendor')->get());
        foreach ($items as $item) {
            $queries = array_merge([$item->name], array_slice(array_filter(array_map('trim', explode(',', (string) $item->meta_keyword))), 0, 5));
            foreach ($queries as $q) {
                if (!VendorMatch::terms($q)) {
                    continue;
                }
                foreach ([[], ['selected_city' => 'Delhi'] + self::DELHI_GPS] as $session) {
                    $res = $this->search(['query' => $q], $session);
                    $this->assertContract($res);
                    $list = $item instanceof Product ? 'products' : 'services';
                    $found = $res->viewData($list)->contains(fn ($i) => $i->id === $item->id);
                    $this->assertTrue($found, "'$q' should find its own $list #{$item->id}");
                    $checked++;
                }
            }
        }
        fwrite(STDERR, "\n  sweep: {$checked} searches over {$items->count()} live items\n");
        $this->assertGreaterThan(100, $checked);
    }
}
