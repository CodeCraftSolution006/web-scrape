"""Unit tests for pagination link discovery."""

from scraper.pagination import discover_pagination_links


def test_auto_pagination_discovers_next_and_numbered_links():
    html = """
    <html>
      <head><link rel="next" href="/items?page=2" /></head>
      <body>
        <nav class="pagination">
          <a href="/items?page=1">1</a>
          <a href="/items?page=2" rel="next">2</a>
          <a href="/items?page=3">3</a>
          <a href="/items?page=2" class="next">Next</a>
          <a href="https://other.example.org/items?page=9">External</a>
          <a href="#">Current</a>
        </nav>
      </body>
    </html>
    """
    urls = discover_pagination_links(
        html=html,
        current_url="https://example.com/items?page=1",
        allowed_hosts={"example.com"},
        mode="auto",
    )
    assert urls == [
        "https://example.com/items?page=2",
        "https://example.com/items?page=3",
    ]


def test_selector_pagination_respects_custom_selector():
    html = """
    <div>
      <a class="custom-next" href="/posts/p2">More Posts</a>
      <a class="other" href="/posts/p99">Ignore</a>
    </div>
    """
    urls = discover_pagination_links(
        html=html,
        current_url="https://example.com/posts/p1",
        allowed_hosts={"example.com"},
        mode="selector",
        next_selector="a.custom-next",
    )
    assert urls == ["https://example.com/posts/p2"]


def test_off_mode_returns_empty():
    html = '<a rel="next" href="/page/2">Next</a>'
    assert (
        discover_pagination_links(
            html=html,
            current_url="https://example.com/page/1",
            allowed_hosts={"example.com"},
            mode="off",
        )
        == []
    )
