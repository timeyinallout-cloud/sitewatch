"""Paused sites, and the sites.toml <-> Foreman list comparison. No network."""
from pathlib import Path

import pytest

from sitewatch import cli
from sitewatch.config import Site, load_sites
from sitewatch.listcheck import compare, foreman_paused, foreman_sites

PAGE = """<div class="site"><div class="site-head"><span class="site-name">https://a.example</span>
<span class="badge badge--up">Operational</span></div></div>
<div class="site"><div class="site-head"><span class="site-name">https://b.example/</span>
<span class="badge badge--down">Down</span></div></div>"""


def test_reads_site_urls_off_the_status_page():
    assert foreman_sites(PAGE) == {"https://a.example", "https://b.example"}


def test_same_lists_is_0():
    code, lines = compare([Site("A", "https://a.example"), Site("B", "https://B.example")],
                          fetch=lambda u: PAGE)
    assert code == 0 and "Same 2" in lines[0]


def test_drift_either_way_is_1_and_names_the_fix():
    code, lines = compare([Site("A", "https://a.example"), Site("C", "https://c.example")],
                          fetch=lambda u: PAGE)
    assert code == 1
    assert any(l.startswith("Only in Foreman: https://b.example") for l in lines)
    assert any(l.startswith("Only in sitewatch: https://c.example") for l in lines)


def test_paused_site_still_on_the_public_page_is_mentioned():
    code, lines = compare([Site("A", "https://a.example"), Site("B", "https://b.example", paused="legal hold")],
                          fetch=lambda u: PAGE)
    assert code == 0 and any("Paused but on Foreman's public status page" in l and "legal hold" in l
                             for l in lines)


PAUSED_PAGE = PAGE.replace('<span class="site-name">https://b.example/</span>',
                           '<span class="site-name" data-paused="1">https://b.example/</span>')


def test_reads_foremans_paused_marker():
    assert foreman_paused(PAUSED_PAGE) == {"https://b.example"}
    assert foreman_sites(PAUSED_PAGE) == {"https://a.example", "https://b.example"}
    assert foreman_paused(PAGE) == set()


def test_paused_in_both_is_quiet():
    code, lines = compare([Site("A", "https://a.example"), Site("B", "https://b.example", paused="legal hold")],
                          fetch=lambda u: PAUSED_PAGE)
    assert (code, lines) == (0, ["Same 2 site(s) in both lists."])


def test_paused_only_in_foreman_is_mentioned():
    code, lines = compare([Site("A", "https://a.example"), Site("B", "https://b.example")],
                          fetch=lambda u: PAUSED_PAGE)
    assert code == 0 and any(l.startswith("Paused in Foreman but still crawled") for l in lines)


@pytest.mark.parametrize("fetch", [lambda u: (_ for _ in ()).throw(OSError("503")), lambda u: "<html></html>"])
def test_unreadable_foreman_list_is_could_not_check_not_no_drift(fetch):
    code, lines = compare([Site("A", "https://a.example")], fetch=fetch)
    assert code == 3 and lines[0].startswith("COULD NOT CHECK")


def _toml(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "sites.toml"
    p.write_text(body)
    return p


def test_paused_needs_a_written_reason(tmp_path):
    p = _toml(tmp_path, '[[site]]\nname="A"\nbase_url="https://a.example"\npaused=true\n')
    with pytest.raises(ValueError, match="reason"):
        load_sites(p)
    p = _toml(tmp_path, '[[site]]\nname="A"\nbase_url="https://a.example"\npaused="  "\n')
    with pytest.raises(ValueError, match="reason"):
        load_sites(p)


def test_run_lists_paused_sites_and_does_not_crawl_them(tmp_path, monkeypatch, capsys):
    p = _toml(tmp_path, '[[site]]\nname="A"\nbase_url="https://a.example"\npaused="legal hold"\n')
    monkeypatch.setattr(cli, "run_all", lambda *a, **k: pytest.fail("a paused site was crawled"))
    assert cli.main(["run", "--config", str(p), "--reports-dir", str(tmp_path / "r")]) == 0
    out = capsys.readouterr().out
    assert "PAUSED A (https://a.example): not crawled. legal hold" in out


def test_the_real_sites_toml_loads():
    sites = load_sites(Path(__file__).resolve().parent.parent / "sites.toml")
    by = {s.name: s for s in sites}
    assert by["PrivacyScan"].paused and by["SignalMarketplace"].paused and not by["ExposureGuard"].paused
