"""Unit tests for the comprehensive HTML extraction engine."""

from scraper.extractor import extract_page_data


def test_extract_everything_from_rich_html():
    html = """<!doctype html>
    <html lang="en">
      <head>
        <title>Sample Catalog Page</title>
        <meta name="description" content="Comprehensive test page" />
        <meta name="keywords" content="catalog, test" />
        <meta name="author" content="QA Team" />
        <meta name="robots" content="index, follow" />
        <meta property="og:title" content="OG Catalog" />
        <meta name="twitter:card" content="summary" />
        <link rel="canonical" href="/catalog" />
        <script type="application/ld+json">
          {"@context": "https://schema.org", "@type": "WebPage", "name": "Catalog"}
        </script>
        <style>.hidden { display: none; }</style>
      </head>
      <body>
        <header>
          <h1>Main Catalog Heading</h1>
          <h2>Subheading</h2>
          <nav>
            <a href="/about">About Us</a>
            <a href="/about"></a>
            <a href="https://external.example.org/docs" rel="nofollow">External Docs</a>
            <a href="#top">Back to top</a>
            <a href="mailto:test@example.com">Email</a>
          </nav>
        </header>
        <main>
          <p>First paragraph of useful text.</p>
          <p>Second paragraph with details.</p>
          <img src="/img/banner.png" alt="Banner" width="800" height="200" />
          <img data-src="/img/lazy.jpg" alt="Lazy Photo" loading="lazy" />
          <table>
            <caption>Pricing</caption>
            <thead>
              <tr><th>Plan</th><th>Price</th></tr>
            </thead>
            <tbody>
              <tr><td>Starter</td><td>$0</td></tr>
              <tr><td>Pro</td><td>$19</td></tr>
            </tbody>
          </table>
          <dl>
            <dt>Founded</dt>
            <dd>2026</dd>
          </dl>
          <ul>
            <li>Feature One</li>
            <li>Feature Two</li>
          </ul>
          <iframe src="/embed/demo" title="Demo Video"></iframe>
        </main>
        <script>console.log("should not appear in extracted text");</script>
      </body>
    </html>
    """

    data = extract_page_data(
        html=html,
        url="https://shop.example.com/catalog",
        final_url="https://shop.example.com/catalog",
        allowed_hosts={"shop.example.com"},
        status_code=200,
        content_type="text/html; charset=utf-8",
        depth=0,
        source_url="seed",
    )

    assert data["title"] == "Sample Catalog Page"
    assert data["language"] == "en"
    assert data["canonical_url"] == "https://shop.example.com/catalog"
    assert data["meta"]["description"] == "Comprehensive test page"
    assert data["meta"]["author"] == "QA Team"
    assert data["meta"]["og"]["title"] == "OG Catalog"
    assert data["meta"]["twitter"]["card"] == "summary"
    assert len(data["structured_data"]) == 1
    assert data["structured_data"][0]["@type"] == "WebPage"

    assert data["h1"] == ["Main Catalog Heading"]
    assert data["headings"] == [
        {"level": "h1", "text": "Main Catalog Heading"},
        {"level": "h2", "text": "Subheading"},
    ]
    assert len(data["paragraphs"]) == 2
    assert "should not appear in extracted text" not in data["text"]
    assert "First paragraph of useful text." in data["text"]

    assert data["internal_links"] == ["https://shop.example.com/about"]
    assert data["external_links"] == ["https://external.example.org/docs"]
    ext_link = next(item for item in data["links"] if not item["is_internal"])
    assert ext_link["is_nofollow"] is True

    assert [img["src"] for img in data["images"]] == [
        "https://shop.example.com/img/banner.png",
        "https://shop.example.com/img/lazy.jpg",
    ]
    assert len(data["tables"]) == 1
    assert data["tables"][0]["caption"] == "Pricing"
    assert data["tables"][0]["headers"] == ["Plan", "Price"]
    assert data["tables"][0]["rows"] == [["Starter", "$0"], ["Pro", "$19"]]
    assert data["definition_lists"] == [{"term": "Founded", "definition": "2026"}]
    assert data["lists"] == [{"type": "ul", "items": ["Feature One", "Feature Two"], "item_count": 2}]
    assert data["media"] == [{"tag": "iframe", "src": "https://shop.example.com/embed/demo", "title": "Demo Video"}]
    assert len(data["content_hash"]) == 64
