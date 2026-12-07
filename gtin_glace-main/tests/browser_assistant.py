"""Verificações com Playwright e um banco isolado, sem requisições ao Gemini."""

import os
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

import run
from assistant.gemini import GeminiFailure
from blueprints.assistant import ERRORS


WIDTHS = (1920, 1440, 1280, 1024, 768, 390)
PAGES = ("/dashboard", "/", "/pedidos", "/receitas", "/scanner")
ASSETS = {
    "cdn.tailwindcss.com": "tailwind.js",
    "cdn.plot.ly": "plotly.js",
    "unpkg.com": "scanner.js",
    "cdnjs.cloudflare.com": {
        "all.min.css": "fa.css",
        "fa-regular-400.woff2": "fa-regular-400.woff2",
        "fa-solid-900.woff2": "fa-solid-900.woff2",
    },
}


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


def prepare_database():
    run.init_db()
    with closing(run.get_db_connection()) as conn, conn:
        conn.execute("INSERT INTO ingredientes (nome, quantidade, un_medida, custo_medio_base) "
                     "VALUES ('Farinha de teste', 6000, 'g', .015)")
        conn.execute("INSERT INTO categorias_receitas (nome) VALUES ('Categoria de teste')")
        conn.execute("INSERT INTO receitas (categoria_id, nome, preco_venda, tempo, preparo) "
                     "VALUES (1, 'Receita ilustrativa com nome extenso', 25, 30, 'Misturar')")
        conn.execute("INSERT INTO receita_ingredientes (receita_id, ingrediente_id, quantidade) "
                     "VALUES (1, 1, 300)")


def fake_generate(_config, _module, _articles, _history, question):
    if "teste de timeout" in question:
        raise GeminiFailure("timeout")
    if "teste de erro" in question:
        raise GeminiFailure("provider")
    if "teste de modelo" in question:
        raise GeminiFailure("model")
    if "teste de limite" in question:
        raise GeminiFailure("quota", 60)
    time.sleep(0.25)
    yield "Abra **Controle de Ingredientes**.\n\n1. Consulte [[ingredientes]].\n2. Busque pelo nome."
    time.sleep(1.25)
    yield (
        "\n\n- Veja [[receitas]].\n- Confira o saldo."
        "\n\n<em>Texto literal</em> [[inventado]] [site](https://example.invalid).\n\n"
        + ("Consulte a quantidade na tabela. " * 45).strip()
    )


class BrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        previous = os.getcwd()
        cls.addClassCleanup(os.chdir, previous)
        os.chdir(folder.name)
        prepare_database()
        original = run.app.extensions["glace_assistant"]
        cls.addClassCleanup(run.app.extensions.__setitem__, "glace_assistant", original)
        cls.config = replace(
            original, enabled=True, key="mock-credential-for-tests", free_tier_confirmed=True,
            model="gemini-3.8-flash", free_models=frozenset({"gemini-3.8-flash"}),
            session_rpm=60, session_rpd=100, global_rpm=60, global_rpd=100,
            quota_path=Path(folder.name) / "quota.sqlite3",
        )
        run.app.extensions["glace_assistant"] = cls.config
        cls.provider = cls.enterClassContext(patch("blueprints.assistant.generate", side_effect=fake_generate))
        server = make_server("127.0.0.1", 0, run.app, threaded=True, request_handler=QuietHandler)
        port = server.server_port
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.url = f"http://127.0.0.1:{port}"
        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch(channel=os.getenv("GLACE_BROWSER_CHANNEL") or None)
        cls.addClassCleanup(cls.browser.close)
        cls.assets = os.getenv("GLACE_BROWSER_ASSETS")

    def setUp(self):
        run.app.extensions["glace_assistant"] = self.config
        self.config.quota_path.unlink(missing_ok=True)
        self.provider.reset_mock()

    def page(self, width, *, reduced=False):
        context = self.browser.new_context(
            viewport={"width": width, "height": 850},
            reduced_motion="reduce" if reduced else "no-preference",
        )
        self.addCleanup(context.close)
        if self.assets:
            context.route("https://**/*", self.cached_asset)
        return context.new_page()

    def cached_asset(self, route):
        url = urlsplit(route.request.url)
        filename = ASSETS.get(url.hostname)
        if isinstance(filename, dict):
            filename = filename.get(url.path.rsplit("/", 1)[-1])
        if not filename:
            route.abort()
        else:
            suffix = Path(filename).suffix
            mime = {".js": "application/javascript", ".css": "text/css", ".woff2": "font/woff2"}
            route.fulfill(path=Path(self.assets) / filename, content_type=mime[suffix])

    def no_horizontal_overflow(self, page, content=True):
        sizes = page.evaluate("({ actual: document.documentElement.scrollWidth, viewport: innerWidth })")
        self.assertLessEqual(sizes["actual"], sizes["viewport"])
        if content:
            self.assertTrue(page.locator("#glace-content").evaluate("el => el.scrollWidth <= el.clientWidth + 1"))

    def charts_fit(self, page):
        page.wait_for_function("""() => Array.from(document.querySelectorAll('.glace-chart'))
            .every(el => el._fullLayout && Math.abs(el._fullLayout.width - el.clientWidth) <= 3)""")
        page.wait_for_function("""() => Array.from(document.querySelectorAll('.glace-chart .legend'))
            .every(el => {
                const chart = el.closest('.glace-chart').getBoundingClientRect();
                const legend = el.getBoundingClientRect();
                return legend.left >= chart.left - 2 && legend.right <= chart.right + 2
                    && legend.top >= chart.top - 2 && legend.bottom <= chart.bottom + 2;
            })""")

    def test_layout_and_routes_at_six_widths(self):
        for width in WIDTHS:
            page = self.page(width)
            for route in PAGES:
                with self.subTest(width=width, path=route):
                    page.goto(self.url + route)
                    toggle = page.locator("#glace-assistant-toggle")
                    content = page.locator("#glace-content")
                    panel = page.locator("#glace-assistant")
                    expect(toggle).to_have_attribute("aria-expanded", "false")
                    expect(panel).to_be_hidden()
                    if route == "/dashboard":
                        self.charts_fit(page)
                    self.no_horizontal_overflow(page)
                    before = content.bounding_box()
                    toggle.click()
                    expect(toggle).to_have_attribute("aria-expanded", "true")
                    expect(panel).to_be_visible()
                    expect(page.locator(".ga-suggestion")).to_have_count(3)
                    compact = width < 1120
                    page.wait_for_function(
                        "() => document.querySelector('#glace-assistant').offsetWidth >= 375"
                    )
                    if compact:
                        expect(content).to_be_hidden()
                        self.assertAlmostEqual(panel.bounding_box()["width"], width, delta=1)
                    else:
                        if route == "/dashboard":
                            self.charts_fit(page)
                        after = content.bounding_box()
                        docked = panel.bounding_box()
                        self.assertAlmostEqual(docked["width"], 376, delta=1)
                        self.assertAlmostEqual(before["width"] - after["width"], 376, delta=2)
                        self.assertLessEqual(after["x"] + after["width"], docked["x"] + 1)
                    self.assertGreaterEqual(panel.bounding_box()["y"], page.locator("body header").first.bounding_box()["height"])
                    self.assertLessEqual(page.locator("#ga-message").bounding_box()["y"] + 45, 850)
                    self.no_horizontal_overflow(page, content=not compact)

                    if compact:
                        page.keyboard.press("Escape")
                        expect(toggle).to_be_focused()
                    if route in {"/", "/receitas"}:
                        self.check_form(page, route)
                    if route in {"/", "/pedidos"}:
                        table = page.locator("table")
                        self.assertTrue(table.evaluate("""el => {
                            const area = el.parentElement;
                            return getComputedStyle(area).overflowX === 'auto'
                                && area.getBoundingClientRect().right <= innerWidth;
                        }"""))
                    if route == "/scanner":
                        expect(page.locator("#mockGtin")).to_be_visible()
                        if width == 390:
                            page.locator("#mockGtin").fill("7890000000001")
                            page.get_by_role("button", name="Ok", exact=True).click()
                            expect(page.get_by_role("heading", name="Novo Produto Detectado")).to_be_visible()
                            page.get_by_role("button", name="Escanear Outro").click()
                            expect(page.locator("#actionModal")).to_be_hidden()
                    if not compact:
                        page.locator("#ga-close").click()
                        expect(toggle).to_be_focused()
                    expect(panel).to_be_hidden()
                    if route == "/dashboard":
                        self.charts_fit(page)
                    page.wait_for_function(
                        "width => Math.abs(document.querySelector('#glace-content').getBoundingClientRect().width - width) <= 1",
                        arg=before["width"],
                    )
                    self.assertAlmostEqual(content.bounding_box()["width"], before["width"], delta=1)
                    self.no_horizontal_overflow(page)
            page.close()
        self.provider.assert_not_called()

    def check_form(self, page, route):
        if route == "/":
            page.get_by_role("button", name="Registrar manualmente").click()
            expect(page.locator("#entNome")).to_be_editable()
            page.locator("#entNome").fill("Entrada fictícia")
            expect(page.locator("#entQtdEmbalagens")).to_be_editable()
            page.locator("#modalEntrada button").first.click()
        else:
            page.get_by_role("button", name="Nova Receita").click()
            page.get_by_role("button", name="Adicionar Ingrediente").click()
            expect(page.locator(".ing-select").last).to_be_visible()
            expect(page.locator(".ing-qtd").last).to_be_editable()
            page.get_by_role("button", name="Cancelar").click()

    def test_mobile_history_stream_navigation_and_safe_formatting(self):
        page = self.page(390)
        page.goto(self.url + "/")
        page.locator("#glace-assistant-toggle").click()
        field = page.locator("#ga-message")
        expect(page.locator("#ga-send")).to_be_disabled()
        field.fill("Como consulto o estoque?")
        field.press("Shift+Enter")
        self.assertTrue(field.input_value().endswith("\n"))
        field.press("Enter")
        expect(page.locator("#ga-pending")).to_be_visible()
        expect(page.locator(".ga-draft")).to_contain_text("Controle de Ingredientes")
        expect(page.locator("#ga-log strong")).to_have_text("Controle de Ingredientes")
        expect(page.locator("#ga-log ol li")).to_have_count(2)
        expect(page.locator("#ga-log ul li")).to_have_count(2)
        expect(page.locator("#ga-log em")).to_have_count(0)
        expect(page.locator("#ga-log")).to_contain_text("<em>Texto literal</em>")
        expect(page.locator("#ga-log a")).to_have_count(2)
        expect(page.locator("#ga-log a").first).to_have_attribute("href", "/")
        self.assertGreater(page.locator("#ga-scroll").evaluate("el => el.scrollHeight - el.clientHeight"), 0)
        self.assertEqual(page.evaluate("scrollY"), 0)
        width = field.bounding_box()["width"]
        page.set_viewport_size({"width": 390, "height": 460})
        page.wait_for_function("document.querySelector('#ga-message').getBoundingClientRect().bottom < innerHeight")
        self.assertEqual(field.bounding_box()["width"], width)
        page.locator("#ga-close").click()
        page.locator("#glace-assistant-toggle").click()
        expect(page.locator("#ga-log > li")).to_have_count(2)
        page.locator("#ga-log").get_by_role("link", name="Receitas").click()
        expect(page).to_have_url(self.url + "/receitas")
        expect(page.locator("#ga-log > li")).to_have_count(2)
        page.reload()
        expect(page.locator("#ga-log > li")).to_have_count(2)
        page.locator("#glace-menu-toggle").click()
        page.locator("#mobileMenu").get_by_role("link", name="Pedidos").click()
        expect(page).to_have_url(self.url + "/pedidos")
        expect(page.locator("#ga-log > li")).to_have_count(2)
        page.locator("#ga-new").click()
        expect(page.locator("#ga-welcome")).to_be_visible()
        expect(page.locator(".ga-suggestions")).to_contain_text("status do pedido")
        expect(page.locator("#ga-log > li")).to_have_count(0)
        self.assertEqual(self.provider.call_count, 1)

    def test_ui_error_retry_missing_configuration_and_reduced_motion(self):
        page = self.page(1280, reduced=True)
        page.goto(self.url + "/")
        page.locator("#glace-assistant-toggle").click()
        self.assertEqual(page.locator(".glace-workspace").evaluate("el => getComputedStyle(el).transitionDuration"), "0s")
        field = page.locator("#ga-message")
        for query, code in (
            ("Ingredientes, teste de timeout", "timeout"),
            ("Ingredientes, teste de erro", "provider"),
            ("Ingredientes, teste de modelo", "model"),
            ("Ingredientes, teste de limite", "quota"),
        ):
            field.fill(query)
            field.press("Enter")
            expect(page.locator("#ga-error")).to_have_text(ERRORS[code][1])
            expect(page.locator("#ga-pending")).to_be_hidden()
            if code == "timeout":
                page.locator("#ga-retry").click()
                expect(page.locator("#ga-feedback")).to_be_visible()
                expect(page.locator("#ga-pending")).to_be_hidden()
                expect(page.locator("#ga-error")).to_have_text(ERRORS[code][1])
            if code == "quota":
                expect(page.locator("#ga-retry")).to_be_disabled()
        run.app.extensions["glace_assistant"] = replace(self.config, key="")
        page.reload()
        expect(page.locator("#ga-unavailable")).to_have_text(ERRORS["missing_key"][1])
        expect(field).to_be_disabled()
        run.app.extensions["glace_assistant"] = replace(self.config, enabled=False)
        page.reload()
        expect(page.locator("#glace-assistant-toggle")).to_have_count(0)
        expect(page.get_by_role("button", name="Registrar manualmente")).to_be_visible()
