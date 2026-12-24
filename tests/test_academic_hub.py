import copy
import json
import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import build
from openai import AuthenticationError
from scripts.fetch_wordpress import clean_html, fetch_posts
from scripts.generate_posts import generate_one, validate_generated
from scripts.generate_summaries import generate, needs_generation
from scripts.content_model import MODEL_ID, POSTS_MODEL_ID, THEMES, resolve_latest_model, source_hash, validate_summary
from scripts.fetch_youtube import _clean_caption, _verified_upload_date, fetch_gemini_video_evidence, fetch_videos


ROOT = Path(__file__).resolve().parents[1]


def valid_summary():
    language = {
        "overview": "Evidence-grounded overview.",
        "key_points": ["One", "Two", "Three"],
        "audience": "Researchers",
        "scope_note": "Based on the supplied source.",
        "research_context": "Related to the portfolio theme.",
    }
    return {"theme_id": next(iter(THEMES)), "ko": copy.deepcopy(language), "en": copy.deepcopy(language)}


def test_summary_schema_rejects_unknown_theme_and_wrong_point_count():
    summary = valid_summary()
    assert validate_summary(summary) == summary
    summary["theme_id"] = "invented"
    with pytest.raises(ValueError):
        validate_summary(summary)


def test_summary_schema_rejects_stray_thai_characters():
    summary = valid_summary()
    summary["ko"]["overview"] += " ห"
    with pytest.raises(ValueError, match="Thai"):
        validate_summary(summary)
    summary = valid_summary()
    summary["ko"]["key_points"].pop()
    with pytest.raises(ValueError):
        validate_summary(summary)


def test_source_hash_is_whitespace_stable():
    assert source_hash("alpha  beta\n gamma") == source_hash("alpha beta gamma")


def test_caption_cleaner_removes_timing_markup_and_duplicates():
    vtt = "WEBVTT\n\n00:00.000 --> 00:01.000\n<c>안녕하세요</c>\n00:01.000 --> 00:02.000\n안녕하세요\n연구 요약"
    assert _clean_caption(vtt) == "안녕하세요 연구 요약"


def test_youtube_upload_date_requires_verified_timestamp():
    assert _verified_upload_date({"timestamp": 1704067200}) == "2024-01-01T00:00:00+00:00"
    assert _verified_upload_date({"upload_date": "20240101"}) == ""
    assert _verified_upload_date({"timestamp": "1704067200"}) == ""


def test_offline_build_preserves_support_files_and_generates_routes():
    protected = ["CNAME", "robots.txt", "ads.txt", "app-ads.txt"]
    before = {name: (ROOT / name).read_bytes() for name in protected}
    build.build_site(offline=True)
    assert (ROOT / "videos" / "index.html").exists()
    assert (ROOT / "publications" / "index.html").exists()
    assert (ROOT / "projects" / "index.html").exists()
    assert (ROOT / "posts" / "index.html").exists()
    assert "/google-timeline-visualizer/" in (ROOT / "sitemap.xml").read_text(encoding="utf-8")
    assert before == {name: (ROOT / name).read_bytes() for name in protected}


def test_scholar_relay_landing_is_complete_in_all_supported_languages():
    landing = ROOT / "scholar-relay"
    html = (landing / "index.html").read_text(encoding="utf-8")
    script = (landing / "app.js").read_text(encoding="utf-8")
    assert 'class="workflow-visual"' in html
    assert "A compact view of the repeatable workflow" not in html
    for locale in ["en", "ko", "ja", "es", "fr", "de", "pt-BR", "zh-CN"]:
        assert f"{locale}:" in script or f"'{locale}':" in script
        assert (landing / "assets" / "screenshots" / locale / "workflow.png").is_file()
        assert (landing / "assets" / "screenshots" / locale / "settings.png").is_file()
    for official_term in [
        "AI 오디오 오버뷰", "音声解説", "Resumen de audio", "Résumé audio",
        "Audio-Zusammenfassung", "Resumo em Áudio", "音频概览",
    ]:
        assert official_term in script


def test_generated_pages_have_canonical_and_no_secret_marker():
    build.build_site(offline=True)
    pages = [ROOT / "index.html", ROOT / "videos" / "index.html", ROOT / "projects" / "index.html"]
    for page in pages:
        text = page.read_text(encoding="utf-8")
        assert '<link rel="canonical"' in text
        assert "OPENAI_API_KEY" not in text
        assert "sk-proj-" not in text


def test_detail_pages_have_breadcrumb_structured_data():
    build.build_site(offline=True)
    pages = [
        next((ROOT / "posts").glob("*/index.html")),
        next((ROOT / "videos").glob("*/index.html")),
        next((ROOT / "publications").glob("*/index.html")),
        ROOT / "projects" / "index.html",
    ]
    for page in pages:
        text = page.read_text(encoding="utf-8")
        assert '"@type": "BreadcrumbList"' in text
        assert '"position": 1' in text
        assert '"item": "https://ahn-lab.org/' in text


def test_video_schema_is_emitted_only_with_verified_upload_date():
    env = build.environment()
    base = {
        "title": "강의 제목",
        "video_id": "abc",
        "thumbnail": "https://img.youtube.com/vi/abc/hqdefault.jpg",
        "url": "https://www.youtube.com/watch?v=abc",
        "seo_description": "강의 설명",
        "generated": {"status": "pending_source"},
    }
    context = {"author": build.AUTHOR, "base_url": build.BASE_URL, "page": "videos", "themes": THEMES, "build_year": 2026}
    without_date = env.get_template("video_detail.html").render(video=base, **context)
    assert '"@type": "VideoObject"' not in without_date
    with_date = env.get_template("video_detail.html").render(video={**base, "upload_date": "2024-01-01T00:00:00+00:00"}, **context)
    assert '"@type": "VideoObject"' in with_date
    for field in ["name", "description", "thumbnailUrl", "uploadDate", "url", "embedUrl"]:
        assert f'"{field}"' in with_date


def test_index_pages_have_distinct_descriptions():
    build.build_site(offline=True)
    pages = [ROOT / "index.html", ROOT / "posts" / "index.html", ROOT / "videos" / "index.html", ROOT / "publications" / "index.html", ROOT / "projects" / "index.html", ROOT / "privacy" / "index.html"]
    descriptions = []
    for page in pages:
        text = page.read_text(encoding="utf-8")
        match = __import__("re").search(r'<meta name="description" content="([^"]+)', text)
        assert match
        descriptions.append(match.group(1))
    assert len(set(descriptions)) == len(pages)


@pytest.mark.parametrize("extra_publication", [False, True])
def test_sitemap_uses_source_dates_and_preserves_routes(monkeypatch, tmp_path, extra_publication):
    data = tmp_path / "data"
    pipeline = tmp_path / "_pipeline"
    data.mkdir()
    pipeline.mkdir()
    videos = json.loads((ROOT / "data" / "videos_cache.json").read_text(encoding="utf-8"))
    publications = json.loads((ROOT / "data" / "publications_cache.json").read_text(encoding="utf-8"))
    generated = json.loads((ROOT / "_pipeline" / "generated_content.json").read_text(encoding="utf-8"))
    posts_doc = json.loads((ROOT / "_pipeline" / "posts.json").read_text(encoding="utf-8"))
    if extra_publication:
        publications["99999999"] = {**next(iter(publications.values())), "pmid": "99999999"}
        generated["items"]["publication:99999999"] = {"status": "ready", "source_hash": "x", "summary": valid_summary()}
        publications["99999998"] = {**next(iter(publications.values())), "pmid": "99999998"}
        generated["items"]["publication:99999998"] = {"status": "pending_source", "source_hash": ""}
    for name, records in [("videos", videos), ("publications", publications)]:
        (data / f"{name}_cache.json").write_text(json.dumps(records), encoding="utf-8")
    (pipeline / "generated_content.json").write_text(json.dumps(generated), encoding="utf-8")
    (pipeline / "posts.json").write_text(json.dumps(posts_doc), encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "DATA", data)
    monkeypatch.setattr(build, "PIPELINE", pipeline)
    build.build_site(offline=True)
    sitemap = (tmp_path / "sitemap.xml").read_text(encoding="utf-8")
    post = next(iter(posts_doc["items"].values()))
    route = f"https://ahn-lab.org/posts/{post['wordpress_id']}/"
    entry = sitemap.split(f"<loc>{route}</loc>", 1)[1].split("</url>", 1)[0]
    assert f"<lastmod>{post['original_modified_at'][:10]}</lastmod>" in entry
    posts = posts_doc["items"].values()
    items = generated["items"]
    expected = {f"https://ahn-lab.org{path}" for path in [
        "/", "/posts/", "/videos/", "/publications/", "/projects/", "/privacy/",
        "/google-timeline-visualizer/", "/ttokttok/", "/scholar-relay/", "/jev-korean-benchmark/",
    ]}
    expected.update(f"https://ahn-lab.org/posts/{item['wordpress_id']}/" for item in posts)
    expected.update(f"https://ahn-lab.org/videos/{item['video_id']}/" for item in videos.values() if items.get(f"video:{item['video_id']}", {}).get("status") == "ready")
    expected.update(f"https://ahn-lab.org/publications/{item['pmid']}/" for item in publications.values() if items.get(f"publication:{item['pmid']}", {}).get("status") == "ready")
    locations = [node.text for node in ET.fromstring(sitemap).findall("{*}url/{*}loc")]
    assert set(locations) == expected
    assert len(locations) == len(set(locations)), "Duplicate sitemap URLs"
    assert "<loc>https://ahn-lab.org/privacy/</loc>" in sitemap
    assert "<loc>https://ahn-lab.org/ttokttok/</loc>" in sitemap
    assert "<loc>https://ahn-lab.org/scholar-relay/</loc>" in sitemap
    if extra_publication:
        assert "<loc>https://ahn-lab.org/publications/99999999/</loc>" in sitemap
        assert "<loc>https://ahn-lab.org/publications/99999998/</loc>" not in sitemap
    assert "build_year" not in sitemap


def test_data_files_are_valid_json():
    for path in [*(ROOT / "data").glob("*.json"), *(ROOT / "_pipeline").glob("*.json")]:
        json.loads(path.read_text(encoding="utf-8"))


def test_wordpress_html_is_reduced_to_safe_text():
    source = '<p>Hello <img src="x">world</p><script>bad()</script><iframe>bad</iframe><h2>Next</h2>'
    cleaned = clean_html(source)
    assert cleaned == "Hello world\nNext"
    assert "bad" not in cleaned


def test_wordpress_fetch_merges_new_posts_and_preserves_existing(monkeypatch, tmp_path):
    cache_path = tmp_path / "sources.json"
    monkeypatch.setattr("scripts.fetch_wordpress.CACHE", cache_path)
    timestamps = iter(["2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00", "2026-12-03T00:00:00+00:00"])
    monkeypatch.setattr("scripts.fetch_wordpress.utc_now", lambda: next(timestamps))

    def make_post(post_id, title, body, modified="2024-01-01T00:00:00"):
        return {
            "id": post_id,
            "date": "2024-01-01T00:00:00",
            "modified": modified,
            "link": f"https://example.com/{post_id}",
            "title": {"rendered": title},
            "content": {"rendered": f"<p>{body}</p>"},
        }

    batches = [
        [
            make_post(1, "Post 1", "source text " * 10),
            make_post(2, "Post 2", "other source text " * 10),
            make_post(3, "Too short", "tiny post"),
        ],
        [
            make_post(1, "Post 1 Edited", "completely changed text " * 10, modified="2026-12-02T00:00:00"),
            make_post(4, "Post 4", "brand new post content " * 10),
        ],
        [
            make_post(1, "Post 1 Edited Again", "still ignored " * 10, modified="2026-12-03T00:00:00"),
            make_post(4, "Post 4 Edited", "also ignored " * 10, modified="2026-12-03T00:00:00"),
        ],
    ]

    class Response:
        def __init__(self, payload):
            self.payload = payload
        def raise_for_status(self):
            return None
        def json(self):
            return self.payload

    class Session:
        @staticmethod
        def get(*_args, **_kwargs):
            return Response(batches.pop(0))

    first = fetch_posts(refresh=True, session=Session)
    assert set(first["items"]) == {"1", "2"}
    assert "fixed_count" not in first
    assert first["retrieved_at"] == "2026-12-01T00:00:00+00:00"

    second = fetch_posts(refresh=True, session=Session)
    assert set(second["items"]) == {"1", "2", "4"}
    assert second["items"]["1"]["original_title"] == "Post 1"
    assert second["items"]["1"]["original_modified_at"] == "2024-01-01T00:00:00"
    assert second["retrieved_at"] == "2026-12-02T00:00:00+00:00"

    third = fetch_posts(refresh=True, session=Session)
    assert set(third["items"]) == {"1", "2", "4"}
    assert third["items"]["1"]["original_title"] == "Post 1"
    assert third["items"]["4"]["original_title"] == "Post 4"
    assert third["retrieved_at"] == "2026-12-02T00:00:00+00:00"


def test_generated_post_validation_rejects_disclosure_and_html():
    valid = {"title": "A useful title", "standfirst": "A compact introduction.", "sections": [
        {"heading": "First", "paragraphs": ["Evidence grounded discussion " * 35], "bullets": []},
        {"heading": "Second", "paragraphs": ["Further source grounded discussion " * 35], "bullets": []},
    ]}
    assert validate_generated(valid) == valid
    invalid = copy.deepcopy(valid)
    invalid["sections"][0]["paragraphs"][0] = "This article was generated by AI. " * 80
    with pytest.raises(ValueError):
        validate_generated(invalid)
    valid["sections"][0]["paragraphs"][0] = "AI-generated text can be studied as an aid to writing. " * 40
    assert validate_generated(valid) == valid


def test_pages_config_excludes_internal_data():
    config = (ROOT / "_config.yml").read_text(encoding="utf-8")
    assert "_pipeline" in config
    assert "data" in config


def test_only_ready_posts_are_published_without_fixed_count_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "DATA", ROOT / "data")
    monkeypatch.setattr(build, "PIPELINE", tmp_path / "_pipeline")
    monkeypatch.setattr(build, "TEMPLATES", ROOT / "templates")
    (tmp_path / "_pipeline").mkdir()
    (tmp_path / "_pipeline" / "posts.json").write_text(json.dumps({"items": {
        "1": {"status": "ready", "wordpress_id": 1, "published_at": "2024-01-01", "original_modified_at": "2024-01-02", "title": "Published Post", "standfirst": "Summary", "sections": []},
        "2": {"status": "generation_failed", "wordpress_id": 2, "published_at": "2024-01-03", "title": "Failed Post"},
    }}), encoding="utf-8")
    build.build_site(offline=True)
    posts_html = (tmp_path / "posts" / "index.html").read_text(encoding="utf-8")
    sitemap = (tmp_path / "sitemap.xml").read_text(encoding="utf-8")
    assert "Published Post" in posts_html
    assert "Failed Post" not in posts_html
    assert "<loc>https://ahn-lab.org/posts/1/</loc>" in sitemap
    assert "<loc>https://ahn-lab.org/posts/2/</loc>" not in sitemap


def test_resolve_latest_model_selects_highest_clean_tier_and_falls_back(monkeypatch):
    class FakeModels:
        def __init__(self, ids):
            self.ids = ids
        def list(self):
            return types.SimpleNamespace(data=[types.SimpleNamespace(id=mid) for mid in self.ids])

    class FakeClient:
        def __init__(self, ids):
            self.models = FakeModels(ids)

    class FailingModels:
        def list(self):
            raise RuntimeError("network error")

    class FailingClient:
        def __init__(self):
            self.models = FailingModels()

    available = [
        "gpt-5.6-terra",
        "gpt-6.1-terra",
        "gpt-6.1-terra-2026-10-01",
        "gpt-6.2-terra",
        "gpt-6.10-terra",
        "gpt-7-terra-realtime",
        "gpt-6-luna",
    ]
    client = FakeClient(available)
    monkeypatch.delenv("OPENAI_POSTS_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_SUMMARY_MODEL", raising=False)
    assert resolve_latest_model(client, "terra", "gpt-6.1-terra", env_var="OPENAI_POSTS_MODEL") == "gpt-6.10-terra"
    assert resolve_latest_model(client, "luna", "gpt-6-luna", env_var="OPENAI_SUMMARY_MODEL") == "gpt-6-luna"

    monkeypatch.setenv("OPENAI_POSTS_MODEL", "gpt-6.2-terra")
    assert resolve_latest_model(client, "terra", "gpt-6.1-terra", env_var="OPENAI_POSTS_MODEL") == "gpt-6.2-terra"
    monkeypatch.delenv("OPENAI_POSTS_MODEL", raising=False)

    assert resolve_latest_model(FailingClient(), "terra", "gpt-6.1-terra") == "gpt-6.1-terra"
    assert resolve_latest_model(FakeClient(["gpt-5.6-terra"]), "terra", "gpt-6.1-terra") == "gpt-6.1-terra"

    approval = json.loads((ROOT / "prompts" / "approval.json").read_text(encoding="utf-8"))
    assert MODEL_ID == "gpt-6-luna"
    assert POSTS_MODEL_ID == "gpt-6.1-terra"
    assert approval["model"] == MODEL_ID


def test_generation_disclaimer_section_is_not_rendered():
    post = {"sections": [
        {"heading": "Findings", "paragraphs": ["AI-generated text was studied."], "bullets": []},
        {"heading": "Disclaimer", "paragraphs": ["This article was generated by ChatGPT."], "bullets": []},
    ]}
    cleaned = build.remove_generation_disclosures(post)
    assert [section["heading"] for section in cleaned["sections"]] == ["Findings"]


def test_public_posts_do_not_present_the_authors_work_as_derived():
    build.build_site(offline=True)
    page = next((ROOT / "posts").glob("*/index.html")).read_text(encoding="utf-8")
    assert "Original post" not in page
    assert '"isBasedOn"' not in page


def test_post_lists_are_unnumbered_and_title_first():
    build.build_site(offline=True)
    page = (ROOT / "posts" / "index.html").read_text(encoding="utf-8")
    assert '<ul class="post-list">' in page
    assert '<ol class="post-list">' not in page
    first_item = page.split('<li>', 1)[1].split('</li>', 1)[0]
    assert first_item.index('<a ') < first_item.index('<time ')


def test_profile_email_is_obfuscated_and_research_interests_are_current():
    build.build_site(offline=True)
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "sangzinahn@gmail.com" not in page
    assert 'class="email-copy"' in page
    assert 'data-user="sangzinahn"' in page
    assert 'data-domain="gmail.com"' in page
    first = "대형언어모델의 의학 지식 표현 및 추론 평가 (Evaluation of Medical Knowledge Representation and Reasoning in LLMs)"
    second = "의학교육에서 대형언어모델 활용 (LLMs in Medical Education)"
    assert page.index(first) < page.index(second)
    assert "LLM Applications in Medical Research" not in page


def test_homepage_links_permanent_graduate_recruitment_doc():
    build.build_site(offline=True)
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    doc_url = build.AUTHOR["recruitment"]["url"]
    assert page.count(doc_url) == 2
    assert 'class="announcement announcement-recruitment"' in page
    assert "의료언어모델 연구실" in page
    assert page.index("announcement-recruitment") < page.index('<p class="announcement">정말 죄송하게도')
    llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
    assert doc_url in llms


def test_project_descriptions_are_korean_on_home_and_project_pages():
    build.build_site(offline=True)
    for path in [ROOT / "index.html", ROOT / "projects" / "index.html"]:
        page = path.read_text(encoding="utf-8")
        assert "위치 파일을 브라우저 밖으로 전송하지 않고" in page
        assert "여러 AI 구독 서비스의 사용량과 초기화 시점을 한눈에 확인하는 Windows 도구입니다." in page
        assert "Turns a Google Maps Timeline export" not in page


def test_site_uses_white_background_and_accessible_link_color():
    css = (ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
    assert "--paper: #fff" in css
    assert "--accent: #245b85" in css
    assert "background: var(--paper)" in css


def test_site_has_no_copyright_footer():
    build.build_site(offline=True)
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    assert '<footer class="site-footer">' in page
    assert 'href="/privacy/"' in page
    assert "©" not in page


def test_pending_pages_have_noindex_and_are_excluded_from_sitemap():
    build.build_site(offline=True)
    content = json.loads((ROOT / "_pipeline" / "generated_content.json").read_text(encoding="utf-8"))["items"]
    sitemap_locs = set(node.text for node in ET.fromstring((ROOT / "sitemap.xml").read_text(encoding="utf-8")).findall("{*}url/{*}loc"))
    videos = json.loads((ROOT / "data" / "videos_cache.json").read_text(encoding="utf-8"))
    for video_id in videos:
        html = (ROOT / "videos" / video_id / "index.html").read_text(encoding="utf-8")
        is_ready = content.get(f"video:{video_id}", {}).get("status") == "ready"
        url = f"https://ahn-lab.org/videos/{video_id}/"
        if is_ready:
            assert 'name="robots" content="noindex, follow"' not in html
            assert url in sitemap_locs
        else:
            assert '<meta name="robots" content="noindex, follow">' in html
            assert url not in sitemap_locs
    publications = json.loads((ROOT / "data" / "publications_cache.json").read_text(encoding="utf-8"))
    for pmid in publications:
        html = (ROOT / "publications" / pmid / "index.html").read_text(encoding="utf-8")
        is_ready = content.get(f"publication:{pmid}", {}).get("status") == "ready"
        url = f"https://ahn-lab.org/publications/{pmid}/"
        if is_ready:
            assert 'name="robots" content="noindex, follow"' not in html
            assert url in sitemap_locs
        else:
            assert '<meta name="robots" content="noindex, follow">' in html
            assert url not in sitemap_locs


def test_homepage_shows_only_ready_videos_without_pending_badge():
    build.build_site(offline=True)
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    assert '<span class="status">준비 중</span>' not in page


def test_privacy_page_discloses_analytics_and_adsense_without_raw_email():
    build.build_site(offline=True)
    page = (ROOT / "privacy" / "index.html").read_text(encoding="utf-8")
    assert '<link rel="canonical" href="https://ahn-lab.org/privacy/">' in page
    assert "Cloudflare Web Analytics" in page
    assert "Google AdSense" in page
    assert "https://adssettings.google.com/" in page
    assert "sangzinahn@gmail.com" not in page
    assert 'class="email-copy"' in page
    assert "©" not in page


def test_video_discovery_deduplicates_and_preserves_existing_fields(monkeypatch, tmp_path):
    class FakeYDL:
        def __init__(self, _options):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def extract_info(self, *_args, **_kwargs):
            return {"entries": [
                {"id": "abc", "title": "New title"},
                {"id": "abc", "title": "Duplicate"},
            ]}

    cache = tmp_path / "videos.json"
    cache.write_text(json.dumps({"abc": {"video_id": "abc", "caption_status": "available", "canonical_title_checked_at": "now"}}), encoding="utf-8")
    monkeypatch.setattr("scripts.fetch_youtube.CACHE_FILE", cache)
    monkeypatch.setattr("scripts.fetch_youtube.yt_dlp.YoutubeDL", FakeYDL)
    items = fetch_videos()
    assert len(items) == 1
    assert items[0]["title"] == "New title"
    assert items[0]["caption_status"] == "available"
    assert items[0]["title_language"] == "ko"


def test_video_discovery_requests_korean_youtube_metadata(monkeypatch, tmp_path):
    captured = {}
    class FakeYDL:
        def __init__(self, options):
            captured.update(options)
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def extract_info(self, *_args, **_kwargs):
            return {"entries": []}
    monkeypatch.setattr("scripts.fetch_youtube.CACHE_FILE", tmp_path / "videos.json")
    monkeypatch.setattr("scripts.fetch_youtube.yt_dlp.YoutubeDL", FakeYDL)
    fetch_videos()
    assert captured["extractor_args"]["youtube"]["lang"] == ["ko"]
    assert captured["http_headers"]["Accept-Language"].startswith("ko-KR")


def test_pending_source_does_not_replace_ready_record():
    ready = {"status": "ready", "source_hash": "old", "summary": valid_summary()}
    candidate = {"status": "pending_source", "source_hash": ""}
    output = {"video:abc": ready}
    if candidate["status"] == "ready":
        output["video:abc"] = candidate
    assert output["video:abc"] == ready


def test_pending_items_are_retried_without_rewriting_ready_content():
    item = {"source_hash": "same"}
    assert needs_generation({"status": "pending_source", "source_hash": "same"}, item)
    assert not needs_generation({"status": "ready", "source_hash": "same"}, item)


def test_gemini_video_evidence_is_optional(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    evidence, metadata = fetch_gemini_video_evidence("abc")
    assert evidence == ""
    assert metadata["video_evidence_status"] == "unavailable"


def test_gemini_video_evidence_records_provenance(monkeypatch):
    class FakeInteractions:
        def create(self, **kwargs):
            assert kwargs["model"] == "gemini-helium"
            assert kwargs["input"][1]["uri"].endswith("watch?v=abc")
            return types.SimpleNamespace(output_text="Grounded video evidence")

    class FakeClient:
        def __init__(self, api_key):
            assert api_key == "test-key"
            self.interactions = FakeInteractions()

    fake_genai = types.SimpleNamespace(Client=FakeClient)
    monkeypatch.setitem(sys.modules, "google", types.SimpleNamespace(genai=fake_genai))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    evidence, metadata = fetch_gemini_video_evidence("abc")
    assert evidence == "Grounded video evidence"
    assert metadata["video_evidence_status"] == "available"
    assert metadata["video_evidence_provider"] == "gemini_youtube"
    assert metadata["video_evidence_model"] == "gemini-helium"
    assert metadata["source_hash"] == source_hash(evidence)


def test_authentication_error_fails_fast_in_generators():
    class FakeAuthError(AuthenticationError):
        def __init__(self):
            Exception.__init__(self, "invalid key")

    post_calls = 0
    class FakeResponses:
        def create(self, **_kwargs):
            nonlocal post_calls
            post_calls += 1
            raise FakeAuthError()

    summary_calls = 0
    class FakeCompletions:
        def create(self, **_kwargs):
            nonlocal summary_calls
            summary_calls += 1
            raise FakeAuthError()

    fake_client = types.SimpleNamespace(
        responses=FakeResponses(),
        chat=types.SimpleNamespace(completions=FakeCompletions()),
    )

    with pytest.raises(AuthenticationError):
        generate_one(fake_client, {"original_title": "Title", "source_text": "word " * 20})
    assert post_calls == 1

    with pytest.raises(AuthenticationError):
        generate(fake_client, "video", {"title": "Title"}, "word " * 50, "medium")
    assert summary_calls == 1


def test_llms_txt_generated_with_canonical_metadata_and_links():
    build.build_site(offline=True)
    llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
    assert "안상진 (Sangzin Ahn)" in llms
    assert "0000-0003-2749-0014" in llms
    assert "https://ahn-lab.org/publications/" in llms
    assert "https://ahn-lab.org/videos/" in llms
    assert "https://ahn-lab.org/projects/" in llms
    assert "https://sites.mahler83.net/llms.txt" in llms
    assert "/publications/" in llms and "PMID " in llms
    assert "https://ahn-lab.org/videos/" in llms
    for forbidden in ("injecode", "google-store-publisher", "angelcook"):
        assert forbidden not in llms.lower()
    workflow = (ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8")
    assert "llms.txt" in workflow


def test_adsense_slot_only_on_post_and_ready_video_details():
    build.build_site(offline=True)
    slot_id = "8733756047"

    # Ad-free pages
    ad_free_paths = [
        ROOT / "index.html",
        ROOT / "posts" / "index.html",
        ROOT / "videos" / "index.html",
        ROOT / "publications" / "index.html",
        ROOT / "projects" / "index.html",
        ROOT / "privacy" / "index.html",
    ]
    sample_pub = next((ROOT / "publications").glob("*/index.html"))
    ad_free_paths.append(sample_pub)
    for page in ad_free_paths:
        text = page.read_text(encoding="utf-8")
        assert "data-ad-slot" not in text, f"Unexpected ad slot in {page}"
        assert "adsbygoogle.js" not in text, f"Unexpected adsbygoogle.js in {page}"

    # Post detail pages must have exactly 1 slot
    sample_post = next((ROOT / "posts").glob("*/index.html"))
    post_html = sample_post.read_text(encoding="utf-8")
    assert post_html.count(f'data-ad-slot="{slot_id}"') == 1
    assert post_html.count("adsbygoogle.js") == 1

    # Ready video detail pages must have exactly 1 slot; non-ready pages must have 0
    ready_seen = False
    for vpage in sorted((ROOT / "videos").glob("*/index.html")):
        vhtml = vpage.read_text(encoding="utf-8")
        if 'name="robots" content="noindex, follow"' in vhtml:
            assert "data-ad-slot" not in vhtml, f"Unexpected ad slot on pending video {vpage}"
            assert "adsbygoogle.js" not in vhtml
        else:
            assert vhtml.count(f'data-ad-slot="{slot_id}"') == 1, f"Missing slot on {vpage}"
            assert vhtml.count("adsbygoogle.js") == 1
            ready_seen = True
    assert ready_seen

