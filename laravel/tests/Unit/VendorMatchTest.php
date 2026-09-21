<?php

namespace Tests\Unit;

use App\Support\VendorMatch;
use PHPUnit\Framework\TestCase;

/** Same cases as search_db.py test(). Run: php artisan test --filter VendorMatchTest */
class VendorMatchTest extends TestCase
{
    const DELHI = ['city' => 'New Delhi', 'lat' => 28.65, 'lon' => 77.17];
    const NOIDA = ['city' => 'Noida', 'lat' => 28.54, 'lon' => 77.39];
    const MUMBAI = ['city' => 'Mumbai', 'lat' => 19.07, 'lon' => 72.88];
    const GPS = [28.65, 77.17];

    public function test_terms_are_words_in_any_order()
    {
        $this->assertSame(['pvc', 'film'], VendorMatch::terms('  PVC film!'));
        $this->assertSame([], VendorMatch::terms('%_'));
    }

    public function test_location_is_scored_never_filtered()
    {
        $full = VendorMatch::WEIGHTS['location'];
        $this->assertEqualsWithDelta(25, VendorMatch::km(self::GPS, [28.54, 77.39]), 5);
        $this->assertSame($full, VendorMatch::location(['city' => 'delhi'], self::DELHI)[0], 'any case');
        $this->assertTrue(VendorMatch::sameCity('Bawana, Delhi', 'Delhi'));
        $this->assertTrue(VendorMatch::sameCity('New Delhi', 'Delhi'));
        $this->assertTrue(VendorMatch::sameCity('GAUTAM BUDDHA NAGAR', 'Noida'));
        $this->assertTrue(VendorMatch::sameCity('SOUTH EAST DELHI', 'New Delhi'));
        $this->assertFalse(VendorMatch::sameCity('', 'Delhi'));
        $this->assertSame(0, VendorMatch::location(['city' => 'Delhi'], self::NOIDA)[0], 'other city, no GPS');
        $this->assertSame($full / 2, VendorMatch::location(['city' => 'Delhi', 'gps' => self::GPS], self::NOIDA)[0], 'near miss');
        $this->assertSame($full, VendorMatch::location(['gps' => self::GPS], self::NOIDA)[0], 'inside 200 km');
        $this->assertSame($full, VendorMatch::location(['gps' => self::GPS, 'search_type' => 'company'], self::NOIDA)[0], '25 < 50 km');
        $this->assertSame(0, VendorMatch::location(['gps' => self::GPS], self::MUMBAI)[0], 'far: 0 points');
        foreach ([null, ''] as $none) {
            $this->assertSame($full / 2, VendorMatch::location(['gps' => self::GPS], ['city' => '', 'lat' => $none, 'lon' => $none])[0]);
        }
    }

    public function test_exact_fit_ranks_first_and_near_miss_is_kept()
    {
        $req = ['product' => 'machine', 'role' => 'Manufacturer', 'city' => 'Delhi'];
        $exact = self::DELHI + ['role' => 'Manufacturer & Supplier', 'products' => 'milling machine'];
        $near = self::NOIDA + ['role' => 'Supplier', 'products' => 'milling machine'];

        $r = VendorMatch::rank([$near, $exact], $req);

        $this->assertSame($exact, $r[0]['row']);
        $this->assertSame(100, $r[0]['pct']);
        $this->assertSame($near, $r[1]['row'], 'near miss kept, ranked below');
        $this->assertLessThan(100, $r[1]['pct']);
        $this->assertStringContainsString('not Delhi', $r[1]['score']['location'][1]);
    }

    public function test_outside_ignores_unknown_locations()
    {
        $req = ['product' => 'm', 'gps' => [28.0, 77.0]];
        $far = ['city' => '', 'lat' => 40.0, 'lon' => 77.0, 'products' => ''];
        $unknown = ['city' => '', 'lat' => null, 'lon' => null, 'products' => ''];
        $this->assertSame(2, VendorMatch::outside(VendorMatch::rank([$far, $unknown, $far], $req)));
        $this->assertSame(0, VendorMatch::outside(VendorMatch::rank([$unknown], $req)));
    }

    public function test_question_options()
    {
        $rows = [
            ['role' => 'Supplier', 'products' => 'Hand Gloves, Safety Masks'],
            ['role' => 'Supplier', 'products' => 'Safety Gloves, Helmet'],
            ['role' => 'Dealer', 'products' => 'Nitrile Gloves'],
        ];
        $roles = array_column(VendorMatch::roleMenu($rows), 1, 0);
        $this->assertSame(['Manufacturer' => 0, 'Supplier' => 2, 'Dealer' => 1], $roles);
        // 'gloves' is held by all three, so it can't split the set and isn't offered
        $this->assertSame(['safety' => 2], VendorMatch::typeOptions($rows));
    }
}
