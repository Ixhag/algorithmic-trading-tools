"""Parser tests against small hand-made pages shaped like each retailer's real markup."""

import json

from retail_scrapper.collectors import amazon, walmart
from retail_scrapper.collectors.generic import CanadianTire, generic_reviews, ld_product_row
from retail_scrapper.parsing import brand_matches, norm_date, parse_count
from retail_scrapper.universe import clean_company_name, is_consumer_sic

AMAZON_SEARCH = """
<div data-component-type="s-search-result" data-asin="B0AAA11111">
  <h2><span>Logitech MX Master 3S Wireless Mouse</span></h2>
  <i class="a-icon a-icon-star-small a-star-small-4-5"><span class="a-icon-alt">4.6 out of 5 stars</span></i>
  <a href="/dp/B0AAA11111#customerReviews"><span class="a-size-base s-underline-text">(12,345)</span></a>
  <span class="a-size-base a-color-secondary">5K+ bought in past month</span>
  <span class="a-price"><span class="a-offscreen">$89.99</span></span>
  <span class="a-price a-text-price"><span class="a-offscreen">$99.99</span></span></div>
<div data-component-type="s-search-result" data-asin="B0BBB22222">
  <span class="puis-sponsored-label-text">Sponsored</span><h2><span>Generic mouse</span></h2></div>
<div data-component-type="s-search-result" data-asin="B0CCC33333">
  <h2><span>Mouse pad compatible with Logitech</span></h2></div>
"""

AMAZON_PRODUCT = """
<span id="productTitle"> Logitech MX Master 3S </span>
<a id="bylineInfo">Visit the Logitech Store</a>
<span id="acrPopover" title="4.6 out of 5 stars"></span>
<span id="acrCustomerReviewText">12,345 ratings</span>
<div id="corePriceDisplay_desktop_feature_div"><span class="a-price"><span class="a-offscreen">$89.99</span></span>
  <span class="basisPrice"><span class="a-offscreen">$99.99</span></span></div>
<div id="availability"><span>In Stock</span></div>
<span id="social-proofing-faceout-title-tk_bought">5K+ bought in past month</span>
<table id="productDetails_detailBullets_sections1">
 <tr><th>Best Sellers Rank</th><td>#152 in Electronics (See Top 100) #3 in Computer Mice</td></tr>
 <tr><th>UPC</th><td>097855176887</td></tr></table>
<div data-hook="review" id="R1ABC">
  <i data-hook="review-star-rating"><span>2.0 out of 5 stars</span></i>
  <a data-hook="review-title"><span>2.0 out of 5 stars</span><span>Scroll wheel broke</span></a>
  <span data-hook="review-date">Reviewed in the United States on October 3, 2026</span>
  <span data-hook="avp-badge">Verified Purchase</span>
  <span data-hook="review-body"><span>Stopped working after two months.</span></span>
  <span data-hook="helpful-vote-statement">12 people found this helpful</span></div>
<div data-hook="review" id="R2DEF">
  <i data-hook="review-star-rating"><span>5.0 out of 5 stars</span></i>
  <a data-hook="review-title"><span>Great</span></a>
  <span data-hook="review-date">Reviewed in the United States on September 1, 2026</span>
  <span data-hook="review-body">Vine Customer Review of Free Product. Love it.</span></div>
"""


def test_amazon_search_skips_ads_and_accessories():
    rows = amazon.parse_search(AMAZON_SEARCH)
    assert [r["product_id"] for r in rows] == ["B0AAA11111", "B0CCC33333"]
    first = rows[0]
    assert (first["price"], first["list_price"], first["rating"], first["review_count"]) == (89.99, 99.99, 4.6, 12345)
    assert first["bought_recently"].startswith("5K+")
    assert rows[1]["review_count"] == 0          # no stars shown = no reviews yet


def test_amazon_product_and_reviews():
    p = amazon.parse_product(AMAZON_PRODUCT)
    assert p["brand"] == "Logitech"
    assert p["price"] == 89.99 and p["list_price"] == 99.99
    assert p["rating"] == 4.6 and p["review_count"] == 12345
    assert p["rank"] == 152 and p["rank_category"].startswith("Electronics")
    assert p["upc"] == "097855176887" and p["in_stock"] is True
    assert p["bought_recently"].startswith("5K+")
    revs = amazon.parse_reviews(AMAZON_PRODUCT)
    assert revs[0]["title"] == "Scroll wheel broke"
    assert revs[0]["review_date"] == "2026-10-03" and revs[0]["rating"] == 2.0
    assert revs[0]["verified"] and revs[0]["helpful_votes"] == 12
    assert revs[1]["incentivized"]


def _next(data):
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


def test_walmart_search_product_reviews():
    search = _next({"props": {"pageProps": {"initialData": {"searchResult": {"itemStacks": [{"items": [
        {"usItemId": "123", "name": "Hamilton Beach Blender", "brand": "Hamilton Beach",
         "canonicalUrl": "/ip/Hamilton-Beach-Blender/123?athbdg=1", "averageRating": 4.3,
         "numberOfReviews": 812, "availabilityStatusV2": {"value": "IN_STOCK"},
         "priceInfo": {"linePrice": "$29.97", "wasPrice": "$39.99"}}]}]}}}}})
    rows = walmart.parse_search(search)
    assert rows[0] == {"product_id": "123", "url": "https://www.walmart.com/ip/Hamilton-Beach-Blender/123",
                       "title": "Hamilton Beach Blender", "brand": "Hamilton Beach", "price": 29.97,
                       "list_price": 39.99, "rating": 4.3, "review_count": 812, "in_stock": True,
                       "bought_recently": None}
    product = _next({"props": {"pageProps": {"initialData": {"data": {
        "product": {"usItemId": "123", "name": "Hamilton Beach Blender", "brand": "Hamilton Beach",
                    "upc": "040094588888", "availabilityStatus": "OUT_OF_STOCK", "averageRating": 4.2,
                    "numberOfReviews": 812,
                    "priceInfo": {"currentPrice": {"price": 29.97}, "wasPrice": {"price": 39.99}}},
        "reviews": {"customerReviews": [
            {"reviewId": "9", "rating": 1, "reviewTitle": "Leaks", "reviewText": "Leaks everywhere",
             "reviewSubmissionTime": "10/02/2026", "badges": [{"id": "VerifiedPurchaser"}],
             "syndicationSource": {"name": "hamiltonbeach.com"}}]}}}}}})
    p = walmart.parse_product(product)
    assert p["price"] == 29.97 and p["list_price"] == 39.99 and p["in_stock"] is False
    assert p["rating"] == 4.2 and p["review_count"] == 812 and p["upc"] == "040094588888"
    r = walmart.parse_reviews(product)[0]
    assert r["review_date"] == "2026-10-02" and r["verified"] and r["syndicated_from"] == "hamiltonbeach.com"


def test_json_ld_product_and_bazaarvoice_feed():
    html = """<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
      {"@type":"Product","name":"PAW Patrol Lookout Tower","brand":{"@type":"Brand","name":"PAW Patrol"},
       "gtin13":"0778988555555","sku":"0501234P",
       "offers":{"@type":"Offer","price":"79.99","priceCurrency":"CAD","availability":"https://schema.org/InStock"},
       "aggregateRating":{"ratingValue":"4.7","reviewCount":"321"},
       "review":[{"datePublished":"2026-08-01","reviewRating":{"ratingValue":5},"name":"Fun","reviewBody":"Kids love it"}]}]}
    </script>"""
    row = ld_product_row(html)
    assert row["brand"] == "PAW Patrol" and row["price"] == 79.99 and row["currency"] == "CAD"
    assert row["in_stock"] and row["rating"] == 4.7 and row["review_count"] == 321
    assert row["_ld_reviews"][0]["review_date"] == "2026-08-01"
    bv = {"Results": [{"Id": "1", "Rating": 2, "Title": "Meh", "ReviewText": "Broke fast",
                       "SubmissionTime": "2026-09-30T12:00:00.000+00:00", "IsSyndicated": True,
                       "SyndicationSource": {"Name": "spinmaster.com"},
                       "BadgesOrder": ["incentivizedReview"]}]}
    r = generic_reviews(bv["Results"])[0]
    assert r["rating"] == 2 and r["review_date"] == "2026-09-30"
    assert r["incentivized"] and r["syndicated_from"] == "spinmaster.com"


def test_search_link_patterns():
    c = CanadianTire.__new__(CanadianTire)
    rows = c.parse_search('<a href="/en/pdp/yeti-rambler-tumbler-0851234p.html">YETI Rambler</a>')
    assert rows[0]["product_id"] == "0851234p"
    assert rows[0]["url"] == "https://www.canadiantire.ca/en/pdp/yeti-rambler-tumbler-0851234p.html"


def test_helpers():
    assert parse_count("1K+ bought in past month") == 1000
    assert parse_count("2.5K") == 2500
    assert norm_date("Reviewed in Canada on March 9, 2026") == "2026-03-09"
    assert norm_date("1760000000000") is not None
    assert brand_matches("Ninja", "Ninja", None)
    assert not brand_matches("Ninja", "Cuisinart", None)
    assert brand_matches("Shark", None, "Shark Navigator Lift-Away Vacuum")
    assert not brand_matches("Shark", None, "Replacement filter for Shark vacuums")
    assert clean_company_name("HAMILTON BEACH BRANDS HOLDING CO") == "Hamilton Beach"
    assert clean_company_name("Corsair Gaming, Inc.") == "Corsair Gaming"
    assert clean_company_name("MATTEL INC /DE/") == "Mattel"
    assert is_consumer_sic(3944) and is_consumer_sic(5961) and not is_consumer_sic(7372)
