{{-- AI Match Report. In home-search-result.blade.php, above the existing lists:
       @include('website.partials.ai-match-report')
     Needs $matches, $refine, $req from HomeSearchResult. --}}
@if (!empty($matches))
@php
    $n = count($matches);
    $away = \App\Support\VendorMatch::outside($matches);
@endphp
<section class="ai-match-report">
    <h3>{{ $n }} {{ $n === 1 ? 'supplier' : 'suppliers' }} found · best match {{ $matches[0]['pct'] }}%</h3>
    @if ($away)
        <p>Outside your area: {{ $away }}. Shown lower as suggestions, not hidden.</p>
    @endif

    @if ($req['search_type'] === 'products_services')
    {{-- The questions. Answers re-rank the list and never filter it. --}}
    <form method="GET" action="{{ url()->current() }}" class="ai-refine">
        <input type="hidden" name="query" value="{{ $req['product'] }}">
        <input type="hidden" name="search_type" value="products_services">

        <input name="delivery_city" list="ai-cities" placeholder="Delivery city" value="{{ $req['city'] ?? '' }}">
        <datalist id="ai-cities">
            @foreach ($cities as $city)
                <option value="{{ $city->name }}">
            @endforeach
        </datalist>

        @if (count($refine['type']) >= 2)
        <select name="product_type">
            <option value="">Any specific type?</option>
            @foreach ($refine['type'] as $token => $n)
                <option value="{{ $token }}" {{ ($req['type'] ?? '') === $token ? 'selected' : '' }}>{{ $token }} ({{ $n }})</option>
            @endforeach
        </select>
        @endif

        <button type="submit">Find best match</button>
    </form>
    @endif

    @foreach (array_slice($matches, 0, 5) as $m)
        <div class="ai-match">
            <strong>{{ $m['row']['vendor']->company_name }}</strong> · {{ $m['pct'] }}% match
            <div>
                @foreach ($m['score'] as [$pts, $why])
                    <span>{{ $why }}</span>
                @endforeach
            </div>
            @if ($m['row']['products'])
                <small>{{ \Illuminate\Support\Str::limit($m['row']['products'], 90) }}</small>
            @endif
            {{-- add your existing View Profile / Send Inquiry links for $m['row']['vendor'] here --}}
        </div>
    @endforeach
</section>
@endif
