"""Tests for spiderfoot.tasks.report — report generation + MinIO storage helper.

The MinIO client, DB handle, and HTML renderer are mocked so the storage
helper, branding defaults, and the HTML report task run without external
services. _store_report is also used by the export task, so its upload and
fallback behaviour are covered here.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import spiderfoot.tasks.report as report


class TestStoreReport:
    def test_uploads_and_returns_url(self, monkeypatch):
        monkeypatch.setenv("SF_MINIO_ENDPOINT", "minio:9000")
        monkeypatch.setenv("SF_MINIO_SECURE", "false")
        fake_client = MagicMock()
        fake_minio_module = MagicMock()
        fake_minio_module.Minio.return_value = fake_client
        with patch.dict("sys.modules", {"minio": fake_minio_module}):
            url = report._store_report(b"data", "reports/s1/r.pdf", {})
        assert url == "http://minio:9000/sf-reports/reports/s1/r.pdf"
        fake_client.put_object.assert_called_once()

    def test_secure_url_scheme(self, monkeypatch):
        monkeypatch.setenv("SF_MINIO_ENDPOINT", "minio:9000")
        monkeypatch.setenv("SF_MINIO_SECURE", "true")
        fake_minio_module = MagicMock()
        with patch.dict("sys.modules", {"minio": fake_minio_module}):
            url = report._store_report(b"d", "k", {})
        assert url.startswith("https://")

    def test_failure_falls_back_to_minio_uri(self, monkeypatch):
        fake_minio_module = MagicMock()
        fake_minio_module.Minio.side_effect = RuntimeError("minio down")
        with patch.dict("sys.modules", {"minio": fake_minio_module}):
            url = report._store_report(b"d", "reports/x.pdf", {})
        assert url == "minio://reports/x.pdf"


class TestDefaultBranding:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("SF_REPORT_COMPANY", raising=False)
        branding = report._default_branding()
        assert branding["company_name"] == "SpiderFoot"
        assert "primary_color" in branding

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("SF_REPORT_COMPANY", "Acme Corp")
        assert report._default_branding()["company_name"] == "Acme Corp"


class TestGenerateHtmlReport:
    def test_completed(self, monkeypatch):
        dbh = MagicMock()
        dbh.scanInstanceGet.return_value = ["s1", "My Scan", "example.com"]
        dbh.scanResultEvent.return_value = []
        dbh.scanResultSummary.return_value = []
        fake_db_module = MagicMock()
        fake_db_module.SpiderFootDb.return_value = dbh

        renderer = MagicMock()
        renderer.render_html.return_value = "<html>report</html>"
        fake_pdf_module = MagicMock()
        fake_pdf_module.PDFRenderer.return_value = renderer

        with patch.dict("sys.modules", {
            "spiderfoot.db": fake_db_module,
            "spiderfoot.reporting.pdf_renderer": fake_pdf_module,
        }), patch.object(report, "_store_report",
                         return_value="http://minio/sf-reports/r.html"):
            result = report.generate_html_report.run("s1", {})

        assert result["status"] == "completed"
        assert result["storage_url"].endswith("r.html")
        assert result["file_size_bytes"] == len("<html>report</html>")
        renderer.render_html.assert_called_once()


# ---------------------------------------------------------------------------
# generate_pdf_report / generate_html_report error + success paths
# ---------------------------------------------------------------------------

class _RetryCalled(Exception):
    """Raised by the patched ``retry`` so tests can see what it was given."""


def _pdf_modules(dbh, renderer=None, report_gen=None):
    fake_db = MagicMock()
    fake_db.SpiderFootDb.return_value = dbh
    fake_gen = MagicMock()
    if report_gen is not None:
        fake_gen.ReportGenerator.return_value = report_gen
    fake_pdf = MagicMock()
    if renderer is not None:
        fake_pdf.PDFRenderer.return_value = renderer
    return {
        "spiderfoot.db": fake_db,
        "spiderfoot.reporting.report_generator": fake_gen,
        "spiderfoot.reporting.pdf_renderer": fake_pdf,
    }


def _good_dbh():
    dbh = MagicMock()
    dbh.scanInstanceGet.return_value = ["s1", "My Scan", "example.com"]
    dbh.scanResultEvent.return_value = [("ev",)]
    dbh.scanResultSummary.return_value = [("sum",)]
    return dbh


@pytest.fixture
def pdf_task():
    task = report.generate_pdf_report
    with patch.object(task, "update_state") as upd, patch.object(
        task, "retry", side_effect=_RetryCalled
    ) as retry:
        yield task, upd, retry


class TestGeneratePdfReport:
    def test_scan_not_found_retries_with_value_error(self, pdf_task):
        task, upd, retry = pdf_task
        dbh = MagicMock()
        dbh.scanInstanceGet.return_value = None
        with patch.dict("sys.modules", _pdf_modules(dbh)), patch.object(
            report, "_store_report"
        ) as store:
            with pytest.raises(_RetryCalled):
                task.run("missing", {})
        exc = retry.call_args.kwargs["exc"]
        assert isinstance(exc, ValueError)
        assert "Scan missing not found" in str(exc)
        dbh.scanResultEvent.assert_not_called()
        store.assert_not_called()

    def test_success_returns_result_and_stores_pdf(self, pdf_task):
        task, upd, retry = pdf_task
        renderer = MagicMock()
        renderer.render.return_value = (b"%PDF-bytes", 3)
        dbh = _good_dbh()
        mods = _pdf_modules(dbh, renderer=renderer)
        with patch.dict("sys.modules", mods), patch.object(
            report, "_store_report", return_value="http://m/sf-reports/k.pdf"
        ) as store:
            result = task.run("s1", {"a": 1}, template="exec")

        assert result["status"] == "completed"
        assert result["report_id"] == "rpt_s1"
        assert result["storage_url"] == "http://m/sf-reports/k.pdf"
        assert result["storage_key"] == "reports/s1/s1_report.pdf"
        assert result["file_size_bytes"] == len(b"%PDF-bytes")
        assert result["page_count"] == 3
        assert result["template"] == "exec"
        assert result["llm_enhanced"] is False
        store.assert_called_once_with(
            b"%PDF-bytes", "reports/s1/s1_report.pdf", {"a": 1}
        )
        mods["spiderfoot.reporting.pdf_renderer"].PDFRenderer.assert_called_once_with(
            template_name="exec"
        )
        ctx = renderer.render.call_args.args[0]
        assert ctx["scan_name"] == "My Scan"
        assert ctx["target"] == "example.com"
        assert ctx["events"] == [("ev",)]
        assert ctx["include_executive_summary"] is True
        assert ctx["include_raw_data"] is False
        assert "ai_sections" not in ctx
        retry.assert_not_called()
        states = [c.kwargs["meta"]["progress"] for c in upd.call_args_list]
        assert states == [0, 20, 40, 60, 80]

    def test_short_scan_info_uses_defaults(self, pdf_task):
        task, _, _ = pdf_task
        dbh = MagicMock()
        dbh.scanInstanceGet.return_value = ["s1"]
        renderer = MagicMock()
        renderer.render.return_value = (b"x", 1)
        with patch.dict("sys.modules", _pdf_modules(dbh, renderer=renderer)), patch.object(
            report, "_store_report", return_value="u"
        ):
            task.run("s1", {})
        ctx = renderer.render.call_args.args[0]
        assert ctx["scan_name"] == "s1"
        assert ctx["target"] == ""

    def test_custom_branding_overrides_default(self, pdf_task):
        task, _, _ = pdf_task
        renderer = MagicMock()
        renderer.render.return_value = (b"x", 1)
        brand = {"company_name": "Acme"}
        with patch.dict(
            "sys.modules", _pdf_modules(_good_dbh(), renderer=renderer)
        ), patch.object(report, "_store_report", return_value="u"):
            task.run("s1", {}, branding=brand)
        assert renderer.render.call_args.args[0]["branding"] is brand

    def test_llm_enhanced_success_adds_sections(self, pdf_task):
        task, _, _ = pdf_task
        renderer = MagicMock()
        renderer.render.return_value = (b"x", 2)
        ai = MagicMock(executive_summary="All fine")
        gen = MagicMock()
        gen.generate.return_value = ai
        mods = _pdf_modules(_good_dbh(), renderer=renderer, report_gen=gen)
        with patch.dict("sys.modules", mods), patch.object(
            report, "_store_report", return_value="u"
        ):
            result = task.run("s1", {"o": 1}, llm_enhanced=True)
        gen.generate.assert_called_once_with("s1")
        mods["spiderfoot.reporting.report_generator"].ReportGenerator.assert_called_once_with(
            {"o": 1}
        )
        ctx = renderer.render.call_args.args[0]
        assert ctx["ai_sections"] is ai
        assert ctx["executive_summary"] == "All fine"
        assert result["llm_enhanced"] is True

    def test_llm_failure_is_swallowed(self, pdf_task):
        task, _, retry = pdf_task
        renderer = MagicMock()
        renderer.render.return_value = (b"x", 1)
        gen = MagicMock()
        gen.generate.side_effect = RuntimeError("llm down")
        mods = _pdf_modules(_good_dbh(), renderer=renderer, report_gen=gen)
        with patch.dict("sys.modules", mods), patch.object(
            report, "_store_report", return_value="u"
        ):
            result = task.run("s1", {}, llm_enhanced=True)
        ctx = renderer.render.call_args.args[0]
        assert ctx["ai_sections"] is None
        assert "executive_summary" not in ctx
        assert result["status"] == "completed"
        retry.assert_not_called()

    def test_render_failure_retries_with_original_exception(self, pdf_task):
        task, _, retry = pdf_task
        renderer = MagicMock()
        boom = RuntimeError("render broke")
        renderer.render.side_effect = boom
        with patch.dict(
            "sys.modules", _pdf_modules(_good_dbh(), renderer=renderer)
        ), patch.object(report, "_store_report") as store:
            with pytest.raises(_RetryCalled):
                task.run("s1", {})
        retry.assert_called_once_with(exc=boom)
        store.assert_not_called()

    def test_db_import_failure_retries(self, pdf_task):
        task, _, retry = pdf_task
        mods = _pdf_modules(MagicMock())
        mods["spiderfoot.db"] = None  # makes the import raise ImportError
        with patch.dict("sys.modules", mods):
            with pytest.raises(_RetryCalled):
                task.run("s1", {})
        assert isinstance(retry.call_args.kwargs["exc"], ImportError)


class TestGenerateHtmlReportExtra:
    @pytest.fixture
    def html_task(self):
        task = report.generate_html_report
        with patch.object(task, "retry", side_effect=_RetryCalled) as retry:
            yield task, retry

    def test_stores_html_bytes_with_content_type(self, html_task):
        task, retry = html_task
        renderer = MagicMock()
        renderer.render_html.return_value = "<p>é</p>"
        mods = _pdf_modules(_good_dbh(), renderer=renderer)
        with patch.dict("sys.modules", mods), patch.object(
            report, "_store_report", return_value="u"
        ) as store:
            result = task.run("s1", {"k": "v"}, template="t")
        store.assert_called_once_with(
            "<p>é</p>".encode("utf-8"),
            "reports/s1/s1_report.html",
            {"k": "v"},
            content_type="text/html",
        )
        assert result["file_size_bytes"] == len("<p>é</p>".encode("utf-8"))
        mods["spiderfoot.reporting.pdf_renderer"].PDFRenderer.assert_called_once_with(
            template_name="t"
        )
        retry.assert_not_called()

    def test_render_failure_retries(self, html_task):
        task, retry = html_task
        renderer = MagicMock()
        boom = RuntimeError("bad template")
        renderer.render_html.side_effect = boom
        with patch.dict("sys.modules", _pdf_modules(_good_dbh(), renderer=renderer)):
            with pytest.raises(_RetryCalled):
                task.run("s1", {})
        retry.assert_called_once_with(exc=boom)

    def test_missing_scan_retries(self, html_task):
        task, retry = html_task
        dbh = MagicMock()
        dbh.scanInstanceGet.return_value = None  # len(None) -> TypeError
        with patch.dict("sys.modules", _pdf_modules(dbh, renderer=MagicMock())):
            with pytest.raises(_RetryCalled):
                task.run("gone", {})
        assert isinstance(retry.call_args.kwargs["exc"], TypeError)


class TestBrandingAndStoreExtra:
    def test_branding_env_overrides_all_fields(self, monkeypatch):
        monkeypatch.setenv("SF_REPORT_COMPANY", "Acme")
        monkeypatch.setenv("SF_REPORT_LOGO", "http://logo/x.png")
        monkeypatch.setenv("SF_REPORT_COLOR_PRIMARY", "#111111")
        monkeypatch.setenv("SF_REPORT_COLOR_SECONDARY", "#222222")
        monkeypatch.setenv("SF_REPORT_FOOTER", "bye")
        assert report._default_branding() == {
            "company_name": "Acme",
            "logo_url": "http://logo/x.png",
            "primary_color": "#111111",
            "secondary_color": "#222222",
            "footer_text": "bye",
        }

    def test_branding_defaults(self, monkeypatch):
        for var in (
            "SF_REPORT_COMPANY", "SF_REPORT_LOGO", "SF_REPORT_COLOR_PRIMARY",
            "SF_REPORT_COLOR_SECONDARY", "SF_REPORT_FOOTER",
        ):
            monkeypatch.delenv(var, raising=False)
        b = report._default_branding()
        assert b["logo_url"] == ""
        assert b["primary_color"] == "#1a73e8"
        assert b["secondary_color"] == "#34a853"
        assert "SpiderFoot" in b["footer_text"]

    def test_store_report_passes_credentials_and_payload(self, monkeypatch):
        for var in ("SF_MINIO_ACCESS_KEY", "SF_MINIO_SECRET_KEY",
                    "SF_MINIO_REPORTS_BUCKET", "SF_MINIO_SECURE"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("SF_MINIO_ENDPOINT", "m:9000")
        fake_minio = MagicMock()
        client = fake_minio.Minio.return_value
        opts = {"MINIO_ROOT_USER": "root", "MINIO_ROOT_PASSWORD": "pw"}
        with patch.dict("sys.modules", {"minio": fake_minio}):
            report._store_report(b"abc", "k/r.html", opts, content_type="text/html")
        fake_minio.Minio.assert_called_once_with("m:9000", "root", "pw", secure=False)
        args, kwargs = client.put_object.call_args
        assert args == ("sf-reports", "k/r.html")
        assert kwargs["data"].read() == b"abc"
        assert kwargs["length"] == 3
        assert kwargs["content_type"] == "text/html"

    def test_store_report_put_failure_falls_back(self):
        fake_minio = MagicMock()
        fake_minio.Minio.return_value.put_object.side_effect = OSError("denied")
        with patch.dict("sys.modules", {"minio": fake_minio}):
            assert report._store_report(b"d", "reports/y.pdf", {}) == "minio://reports/y.pdf"
