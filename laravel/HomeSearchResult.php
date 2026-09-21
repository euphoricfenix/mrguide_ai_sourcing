<?php
// Replace HomeSearchResult() in the existing controller with the two methods below, and add
//   use App\Support\VendorMatch;
// at the top. The view still gets $services, $products, $companies, $query, $type, $categories
// and $cities. They are now ranked closest-first instead of filtered by city / GPS. New for the view:
// $matches (ranked vendors with % and reasons), $refine (question options) and $req (the requirement).
// The partial also uses $cities for the delivery-city suggestions.
// Render them with @include('website.partials.ai-match-report').

    public function HomeSearchResult(Request $request)
    {
        $query = trim((string) $request->input('query'));
        $type  = $request->search_type;
        $terms = VendorMatch::terms($query);

        if (!$terms) {
            return redirect()->back();
        }

        // The buyer's requirement. All of it is PREFERENCE: it ranks vendors and never hides one
        // (VendorMatch::location() replaces the old city / radius filter). Delivery city defaults to
        // the session city, but the buyer can deliver elsewhere. GPS measures from where the buyer
        // is, so it only counts while delivery is to their own city.
        $sessionCity  = (string) session('selected_city');
        $deliveryCity = trim((string) $request->input('delivery_city')) ?: $sessionCity;
        $lat = session('user_lat');
        $lon = session('user_lon');
        $req = array_filter([
            'product'     => $query,
            'search_type' => $type === 'company' ? 'company' : 'products_services',
            'city'        => $deliveryCity,
            'gps'         => is_numeric($lat) && is_numeric($lon) && strcasecmp($deliveryCity, $sessionCity) === 0
                ? [(float) $lat, (float) $lon] : null,
            'type'        => $request->input('product_type'),
        ]);

        $services  = collect();
        $products  = collect();
        $companies = collect();
        $matches   = [];
        $refine    = [];

        /**
         * ======================
         * PRODUCTS + SERVICES
         * ======================
         */
        if ($type === 'products_services') {

            // Every word must appear, in any order, so "pvc film" also finds "Film, PVC".
            // ponytail: one LIKE per word is a full table scan; move to a FULLTEXT index +
            // MATCH() once products/services grow past ~50k rows.
            $words = function ($q) use ($terms) {
                foreach ($terms as $t) {
                    $q->where(fn ($w) => $w->where('name', 'LIKE', "%{$t}%")
                                           ->orWhere('meta_keyword', 'LIKE', "%{$t}%"));
                }
            };

            $services = Service::with('vendor')->where($words)->has('vendor')->get();
            $products = Product::with('vendor')->where($words)->has('vendor')->get();

            // Score per vendor: one row per vendor with everything of theirs that matched.
            $rows = $products->concat($services)
                ->groupBy(fn ($item) => $item->vendor->id)
                ->map(fn ($items) => $this->matchRow($items->first()->vendor, $items))
                ->values()->all();

            $matches = VendorMatch::rank($rows, $req);
            $refine  = ['type' => VendorMatch::typeOptions($rows)];
        }

        /**
         * ======================
         * COMPANIES
         * ======================
         */
        elseif ($type === 'company') {

            $companies = Vendor::query()
                ->where(function ($q) use ($terms) {
                    foreach ($terms as $t) {
                        $q->where('company_name', 'LIKE', "%{$t}%");
                    }
                })
                ->where(function ($q) {
                    $q->whereNotNull('sub_cat_child_id')
                      ->where('sub_cat_child_id', '!=', '')
                      ->where('sub_cat_child_id', '!=', '[]');
                })
                ->get();

            $matches = VendorMatch::rank($companies->map(fn ($v) => $this->matchRow($v, collect()))->all(), $req);
        }

        // The existing lists keep the same items in the same vendor order as $matches, so ties
        // don't interleave one vendor's items with another's.
        $pos = collect($matches)->mapWithKeys(fn ($m, $i) => [$m['row']['vendor']->id => $i]);
        $products  = $products->sortBy(fn ($p) => $pos[$p->vendor->id])->values();
        $services  = $services->sortBy(fn ($s) => $pos[$s->vendor->id])->values();
        $companies = $companies->sortBy(fn ($v) => $pos[$v->id])->values();

        /**
         * ======================
         * UI DATA
         * ======================
         */
        $categories = Category::whereNull('parent_id')
            ->where('on_banner', true)
            ->with('children.childrenRecursive')
            ->get();

        $cities = City::select('name')->groupBy('name')->get();

        return view('website.home-search-result', compact(
            'services',
            'products',
            'companies',
            'query',
            'type',
            'categories',
            'cities',
            'matches',
            'refine',
            'req'
        ));
    }

    /**
     * One vendor as VendorMatch sees it. There is no 'role' yet: vendors has no manufacturer /
     * supplier field (type = Product/Service, com_type = legal form). Add a business-type column,
     * map it here as 'role', and put VendorMatch::roleMenu() back into $refine to bring the question back.
     */
    private function matchRow($vendor, $items)
    {
        return [
            'vendor'   => $vendor,
            'city'     => (string) $vendor->city,
            'lat'      => $vendor->latitude,
            'lon'      => $vendor->longitude,
            'products' => $items->pluck('name')->implode(', '),
        ];
    }
