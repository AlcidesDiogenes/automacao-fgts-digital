"""
Testes para detecção e recuperação de HTTP 429 (Too Many Requests),
cadência entre empresas e verificador físico/estrutural de documentos baixados.
"""

import threading
from pathlib import Path
from unittest.mock import MagicMock

from conftest import gerar_pdf
from config import settings
from src.modules.fgts_digital.bot import FGTSDigitalBot


def _criar_page_mock(titulo: str = "", corpo: str = ""):
    page = MagicMock()
    page.title.return_value = titulo
    page.inner_text.return_value = corpo
    return page


# ---------------------------------------------------------------------------
# Verificador físico e estrutural de documentos baixados
# ---------------------------------------------------------------------------

def test_verificar_documento_baixado_arquivo_inexistente(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    ok, motivo = bot.verificar_documento_baixado(tmp_path / "inexistente.pdf")
    assert ok is False
    assert "não encontrado no disco" in motivo


def test_verificar_documento_baixado_arquivo_vazio(tmp_path: Path):
    arquivo = tmp_path / "vazio.pdf"
    arquivo.write_bytes(b"")
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    ok, motivo = bot.verificar_documento_baixado(arquivo)
    assert ok is False
    assert "vazio" in motivo


def test_verificar_documento_baixado_cabecalho_invalido(tmp_path: Path):
    arquivo = tmp_path / "erro_429.pdf"
    arquivo.write_text("429 Too Many Requests", encoding="utf-8")
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    ok, motivo = bot.verificar_documento_baixado(arquivo)
    assert ok is False
    assert "PDF" in motivo


def test_verificar_documento_baixado_pdf_valido_com_validacao(tmp_path: Path):
    arquivo = tmp_path / "guia.pdf"
    gerar_pdf(arquivo, ["Guia FGTS 12.345.678/0001-90", "Competencia 10/2026", "Valor R$ 1.234,56"])
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    ok, motivo = bot.verificar_documento_baixado(
        arquivo,
        validacao={"cnpj": "12345678000190", "competencia": "10/2026", "valor": 1234.56},
    )
    assert ok is True
    assert motivo == ""


# ---------------------------------------------------------------------------
# Detecção de HTTP 429 e Backoff
# ---------------------------------------------------------------------------

def test_deteccao_http_429_via_listener_resposta(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    resp = MagicMock()
    resp.status = 429
    resp.url = "https://fgtsdigital.sistema.gov.br/cobranca/api/guias"
    resp.headers = {"Retry-After": "45"}

    bot._ao_receber_resposta(resp)

    assert bot._pagina_com_erro_429() is True
    assert bot._rate_limit_retry_after == 45.0


def test_deteccao_http_429_via_texto_pagina(tmp_path: Path):
    page = _criar_page_mock(
        titulo="429 Too Many Requests",
        corpo="You have sent too many requests in a given amount of time.",
    )
    bot = FGTSDigitalBot(page, tmp_path)
    assert bot._pagina_com_erro_429() is True


def test_tratar_rate_limit_respeita_retry_after_e_limpa_estado(tmp_path: Path, monkeypatch):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    bot._rate_limit_detectado = True
    bot._rate_limit_retry_after = 12.0

    esperas = []
    monkeypatch.setattr(bot, "_esperar_com_cancelamento", lambda s: esperas.append(s) or True)
    monkeypatch.setattr(settings, "FGTS_RATE_LIMIT_BACKOFF_BASE", 5.0)

    tratou = bot._tratar_rate_limit_se_necessario(tentativa=1, contexto="12.345.678/0001-90")

    assert tratou is True
    assert len(esperas) == 1
    assert esperas[0] >= 13.0  # retry_after (12) + jitter (1..5)
    assert bot._rate_limit_detectado is False
    assert bot._rate_limit_retry_after is None


def test_esperar_com_cancelamento_interrompe_com_evento_parar(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    evento = threading.Event()
    evento.set()
    bot._evento_parar = evento

    assert bot._esperar_com_cancelamento(60.0) is False


def test_processar_lote_retenta_quando_recebe_429(tmp_path: Path, monkeypatch):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    monkeypatch.setattr(settings, "FGTS_RATE_LIMIT_MAX_TENTATIVAS", 2)
    monkeypatch.setattr(bot, "_esperar_com_cancelamento", lambda _s: True)
    monkeypatch.setattr(bot, "_intervalo_entre_empresas", lambda: 0.0)

    chamadas = {"troca": 0}

    def fake_trocar_perfil(_cnpj):
        chamadas["troca"] += 1
        if chamadas["troca"] == 1:
            bot._rate_limit_detectado = True
            return {"sucesso": False, "status": "Erro - Rate Limit (429)", "motivo": "429"}
        return {"sucesso": True}

    monkeypatch.setattr(bot, "trocar_perfil", fake_trocar_perfil)
    monkeypatch.setattr(
        bot,
        "emitir_guia_e_relatorios",
        lambda *_args, **_kwargs: {"cnpj": "12345678000190", "status": "Sucesso - Guia Emitida"},
    )

    resultados = bot.processar_lote(
        [{"cnpj": "12345678000190", "cnpj_formatado": "12.345.678/0001-90", "razao_social": "Empresa Teste"}],
        competencia="10/2026",
    )

    assert chamadas["troca"] == 2
    assert len(resultados) == 1
    assert resultados[0]["status"] == "Sucesso - Guia Emitida"


# ---------------------------------------------------------------------------
# Verificação de guia já existente na pasta de saída
# ---------------------------------------------------------------------------

def test_processar_lote_nao_gera_outro_quando_pasta_tem_pdf_mesmo_valor(tmp_path: Path, monkeypatch):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    caminhos = bot._montar_caminhos_empresa("12345678000190", "Empresa Teste", "10/2026")
    gerar_pdf(
        caminhos["caminho_guia"],
        ["Guia FGTS 12.345.678/0001-90", "Competencia 10/2026", "Valor R$ 1.500,00"],
    )

    chamadas = {"portal": 0}
    monkeypatch.setattr(bot, "trocar_perfil", lambda _cnpj: chamadas.__setitem__("portal", chamadas["portal"] + 1))

    resultados = bot.processar_lote(
        [{
            "cnpj": "12345678000190",
            "cnpj_formatado": "12.345.678/0001-90",
            "razao_social": "Empresa Teste",
            "fgts_esperado": 1500.0,
        }],
        competencia="10/2026",
    )

    assert chamadas["portal"] == 0
    assert len(resultados) == 1
    assert resultados[0]["status"] == "Sucesso - Guia Já Existente na Pasta (Mesmo Valor)"
    assert resultados[0]["arquivo_guia"] == caminhos["nome_guia"]


def test_verificar_pasta_detecta_valor_diferente_e_move_para_anteriores(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    caminhos = bot._montar_caminhos_empresa("12345678000190", "Empresa Teste", "10/2026")
    gerar_pdf(
        caminhos["caminho_guia"],
        ["Guia FGTS 12.345.678/0001-90", "Competencia 10/2026", "Valor R$ 1.200,00"],
    )

    check = bot._verificar_guia_existente_na_pasta(
        caminhos["caminho_guia"], "12345678000190", "10/2026", 1500.0
    )
    assert check["existe"] is True
    assert check["mesmo_valor"] is False
    assert "valor diferente" in check["motivo"]

    destino = bot._arquivar_guia_anterior(caminhos["caminho_guia"])
    assert destino is not None
    assert destino.exists()
    assert destino.parent.name == "_anteriores"
    assert not caminhos["caminho_guia"].exists()

