"""`web-fetch` locally: spider first, the paid waterfall after it, the budget ceiling, and the JSON that deploys."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from rb_workflows import cli, document
from rb_workflows.document import MAX_TEXT
from rb_workflows.flows import web_fetch as flow


class FakeStep:
    """A step that answers from a table and records the calls it got."""

    def __init__(self, results: dict[str, dict] | None = None) -> None:
        self.results = results or {}
        self.calls: list[tuple[str, str | None]] = []

    async def __call__(self, url: str, *, proxy: str | None = None) -> dict:
        key = url.rsplit("/", 1)[-1]
        self.calls.append((url, proxy))
        return self.results.get(key, document(url, source="spider", ok=False, reason="blocked"))


@pytest.fixture
def cascade(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeStep]:
    """spider answers for `good` and is blocked for `paid`; exa answers `paid` and nothing else."""
    steps = {
        "spider": FakeStep(
            {
                "good": document("https://a.example/good", source="spider", ok=True, text="from spider", cost_usd=0.0),
                "paid": document("https://a.example/paid", source="spider", ok=False, reason="blocked"),
            }
        ),
        "exa": FakeStep(
            {
                "paid": document("https://a.example/paid", source="exa", ok=True, text="from exa", cost_usd=0.001),
            }
        ),
    }
    monkeypatch.setattr(flow, "ADAPTERS", (("spider", steps["spider"]), ("exa", steps["exa"])))
    return steps


def _asked(step: FakeStep) -> list[str]:
    return [url.rsplit("/", 1)[-1] for url, _ in step.calls]


async def test_spider_is_first_and_the_paid_services_are_not_asked(cascade) -> None:
    result = await flow.web_fetch(["https://a.example/good"])
    found = result["documents"][0]
    assert (found["source"], found["text"], found["tried"]) == ("spider", "from spider", [])
    assert _asked(cascade["exa"]) == []


@pytest.mark.usefixtures("cascade")
async def test_when_spider_returns_nothing_the_waterfall_goes_on() -> None:
    found = (await flow.web_fetch(["https://a.example/paid"]))["documents"][0]
    assert (found["source"], found["text"]) == ("exa", "from exa")
    assert found["tried"] == [{"step": "spider", "reason": "blocked"}]


async def test_every_step_failing_is_a_value_not_an_exception(cascade) -> None:
    result = await flow.web_fetch(["https://a.example/nothing"])
    found = result["documents"][0]
    assert (result["ok"], found["reason"], found["source"]) == (False, "all_steps_failed", "none")
    assert [item["step"] for item in found["tried"]] == ["spider", "exa"]


async def test_the_proxy_reaches_the_first_step(cascade) -> None:
    await flow.web_fetch(["https://a.example/good"], proxy="socks5://p:1")
    assert cascade["spider"].calls == [("https://a.example/good", "socks5://p:1")]


@pytest.mark.usefixtures("cascade")
async def test_the_budget_stops_the_next_url() -> None:
    result = await flow.web_fetch(["https://a.example/paid", "https://a.example/paid"], budget_usd=0.0005)
    assert [doc["reason"] for doc in result["documents"]] == [None, "budget_exhausted"]
    assert result["budget_spent_usd"] == 0.001


async def test_steps_narrow_the_waterfall_and_an_unknown_name_is_refused(cascade) -> None:
    result = await flow.web_fetch(["https://a.example/good"], steps=["exa"])
    assert result["documents"][0]["source"] == "none"  # exa has nothing for `good`
    assert _asked(cascade["spider"]) == []
    with pytest.raises(ValueError, match="no step of"):
        await flow.web_fetch(["https://a.example/x"], steps=["nope"])


async def test_a_raising_step_does_not_kill_the_workflow(cascade, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("service exploded")

    monkeypatch.setattr(flow, "ADAPTERS", (("broken", broken), ("exa", cascade["exa"])))
    found = (await flow.web_fetch(["https://a.example/paid"]))["documents"][0]
    assert found["source"] == "exa"
    assert found["tried"][0]["reason"].startswith("raised:RuntimeError")


@pytest.mark.usefixtures("cascade")
def test_the_cli_prints_the_contract_and_exits_by_the_result(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cli.WORKFLOWS, "web-fetch", flow.web_fetch)
    code = cli.main(["web-fetch", "--urls", "https://a.example/good", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert (code, payload["ok"], payload["documents"][0]["source"]) == (0, True, "spider")


@pytest.mark.usefixtures("cascade")
def test_the_cli_refuses_an_empty_input(capsys) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["web-fetch", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert (stopped.value.code, payload["error"]["code"]) == (2, "INVALID_ARGUMENTS")
    assert payload["error"]["message"].startswith("nothing to fetch")


def test_a_document_is_json_and_carries_its_identity() -> None:
    doc = document("https://a.example/x", source="exa", ok=True, text="a" * 10)
    assert json.loads(json.dumps(doc)) == doc
    assert doc["text_sha256"] and doc["text_truncated"] is False
    big = document("https://a.example/x", source="exa", ok=True, text="b" * (MAX_TEXT + 1))
    assert (big["text_truncated"], len(big["text"])) == (True, MAX_TEXT)


def test_the_package_ships_the_flow_it_documents() -> None:
    root = Path(__file__).resolve().parents[1]
    assert (root / "src/rb_workflows/flows/web_fetch.py").is_file()


def test_the_spider_step_asks_for_the_content_and_ignores_env_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    from rb_workflows import adapters

    seen: dict = {}

    def run(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        page = {"status": 200, "markdown": "text", "final_url": "https://a.example/x", "seo": {"title": "X"}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(page), stderr="")

    monkeypatch.setattr(adapters.subprocess, "run", run)
    found = asyncio.run(adapters.spider("https://a.example/x", proxy="socks5://p:1"))

    assert (found["source"], found["text"]) == ("spider", "text")
    assert seen["argv"][:5] == ["spider", "fetch", "https://a.example/x", "--json", "--include"]
    assert "crawl.proxy_urls=socks5://p:1" in seen["argv"]
    assert "env" not in seen  # inherited as is: spider itself keeps `trust_env` off and picks a writable cache


def test_a_repeat_run_answers_from_the_cache_and_force_asks_the_steps_again(cascade) -> None:
    urls = ["https://a.example/good"]
    first = cli.run("web-fetch", {"urls": urls})
    again = cli.run("web-fetch", {"urls": urls})
    forced = cli.run("web-fetch", {"urls": urls, "force": True})

    assert "cached" not in first and again["cached"] is True
    assert again["documents"] == first["documents"] == forced["documents"]
    assert _asked(cascade["spider"]) == ["good", "good"]  # the repeat paid nothing; the forced run asked again


def test_a_document_carries_the_markup_the_head_and_the_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """`html`, `markdown`, `h1`, `description`, `title`, `url`, `fetched_at` — every view a consumer may want."""
    html = '<html><head><title>T</title><meta name="description" content="D"></head><body><h1>H</h1><p>text</p>'

    class Answer:
        status_code = 200
        url = "https://a.example/x"
        text = html

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, *_args, **_kwargs):
            return Answer()

    from rb_workflows import adapters

    monkeypatch.setattr(adapters.httpx, "AsyncClient", lambda **_kwargs: Client())
    found = asyncio.run(adapters.direct("https://a.example/x"))

    assert (found["url"], found["title"], found["h1"], found["description"]) == ("https://a.example/x", "T", "H", "D")
    assert found["html"] == html and found["markdown"] and found["fetched_at"]


def test_the_markup_is_cut_at_the_same_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkpoint must not carry a megabyte: `html` and `markdown` obey `MAX_TEXT` exactly as `text` does."""
    huge = "<html><body><h1>H</h1>" + "x" * (MAX_TEXT + 100)

    class Answer:
        status_code = 200
        url = "https://a.example/big"
        text = huge

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, *_args, **_kwargs):
            return Answer()

    from rb_workflows import adapters

    monkeypatch.setattr(adapters.httpx, "AsyncClient", lambda **_kwargs: Client())
    found = asyncio.run(adapters.direct("https://a.example/big"))

    assert len(found["html"]) == MAX_TEXT and found["text_truncated"] is True


def test_the_waterfall_is_spider_then_the_paid_services_then_a_plain_get() -> None:
    assert [name for name, _ in flow.ADAPTERS] == ["spider", "exa", "firecrawl", "tavily", "direct"]


class _Page:
    """One answer of a paid service: the status and the JSON body are all a step reads."""

    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self.text = json.dumps(body)
        self._body = body

    def json(self) -> dict:
        return self._body


class _Client:
    """Every `httpx.AsyncClient` of a step, with the request it would send recorded in `sent`."""

    def __init__(self, page: _Page, sent: dict) -> None:
        self.page = page
        self.sent = sent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def post(self, url: str, *, json: dict, headers: dict, **_kwargs) -> _Page:
        self.sent.update(url=url, json=json, headers=headers)
        return self.page


def _firecrawl(monkeypatch: pytest.MonkeyPatch, page: _Page, *, proxy: str | None = None) -> dict:
    from rb_workflows import adapters

    sent: dict = {}
    monkeypatch.setattr(adapters, "binding", lambda service, proxy=None: ("sk-test", proxy))
    monkeypatch.setattr(adapters.httpx, "AsyncClient", lambda **_kwargs: _Client(page, sent))
    found = asyncio.run(adapters.firecrawl("https://a.example/x", proxy=proxy))
    found["_sent"] = sent
    return found


def test_firecrawl_asks_for_markdown_and_html_and_keeps_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _Page(
        200,
        {
            "success": True,
            "data": {
                "markdown": "# H\ntext",
                "html": "<html><body><h1>H</h1></body></html>",
                "metadata": {
                    "title": "T",
                    "description": "D",
                    "statusCode": 200,
                    "url": "https://a.example/x",
                    "cachedAt": "2026-11-26T10:00:00Z",
                },
            },
        },
    )
    found = _firecrawl(monkeypatch, page, proxy="socks5://p:1")

    assert found["_sent"]["url"] == "https://api.firecrawl.dev/v1/scrape"
    assert found["_sent"]["json"] == {
        "url": "https://a.example/x",
        "formats": ["markdown", "html"],
        "onlyMainContent": True,
    }
    assert found["_sent"]["headers"]["Authorization"] == "Bearer sk-test"
    assert (found["ok"], found["source"], found["via"]) == (True, "firecrawl", "proxy")
    assert (found["title"], found["h1"], found["description"]) == ("T", "H", "D")
    assert found["markdown"].startswith("# H") and found["html"].startswith("<html>")
    assert (found["fetched_at"], found["cost_usd"]) == ("2026-11-26T10:00:00Z", None)


def test_firecrawl_refusals_are_reasons_not_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    blocked = _firecrawl(monkeypatch, _Page(403, {"error": "no"}))
    over = _firecrawl(monkeypatch, _Page(500, {"error": "no"}))
    empty = _firecrawl(monkeypatch, _Page(200, {"success": True, "data": {"metadata": {}}}))

    assert (blocked["ok"], blocked["reason"], blocked["status"]) == (False, "blocked", 403)
    assert (over["ok"], over["reason"]) == (False, "http:500")
    assert (empty["ok"], empty["reason"]) == (False, "empty_text")


def test_a_proxy_a_service_refuses_is_dropped_for_the_same_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """`blocked` behind a proxy is retried once without it: the paid API may answer from this machine's own address."""
    asked: list[str | None] = []

    async def picky(url: str, *, proxy: str | None = None) -> dict:
        asked.append(proxy)
        if proxy:
            return document(url, source="firecrawl", ok=False, reason="blocked")
        return document(url, source="firecrawl", ok=True, text="from the unproxied attempt")

    monkeypatch.setattr(flow, "ADAPTERS", (("picky", picky),))
    result = asyncio.run(flow.web_fetch(["https://a.example/good"], proxy="socks5://p:1"))
    found = result["documents"][0]

    assert found["text"] == "from the unproxied attempt"
    assert asked == ["socks5://p:1", None]  # the proxy, then the plain address
    assert found["tried"] == [{"step": "picky", "reason": "blocked", "via": "proxy"}]
