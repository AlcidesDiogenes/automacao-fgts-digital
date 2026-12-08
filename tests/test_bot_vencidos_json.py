"""
Testes para leitura rápida via JSON interno do portal FGTS Digital,
detecção de débitos em aberto/vencidos de competências anteriores e geração da planilha de pendências.
"""

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

from openpyxl import load_workbook

from src.core.excel_manager import ExcelManager
from src.modules.fgts_digital.bot import FGTSDigitalBot


def _criar_page_mock():
    page = MagicMock()
    page.title.return_value = "FGTS Digital"
    page.inner_text.return_value = ""
    return page


def test_captura_json_passiva_e_extracao_valor_api(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)

    resp_lista = MagicMock()
    resp_lista.status = 200
    resp_lista.url = "https://fgtsdigital.sistema.gov.br/cobranca/api/guia-rapida/"
    resp_lista.json.return_value = [
        {"competencia": "202611", "status": "Aberta", "vlTotal": 2500.45},
    ]

    resp_v2 = MagicMock()
    resp_v2.status = 200
    resp_v2.url = "https://fgtsdigital.sistema.gov.br/cobranca/api/guia-rapida/v2/202611"
    resp_v2.json.return_value = {
        "agrupamentos": [
            {
                "tipo": "Mensal",
                "pagamentoAte": "2026-12-20",
                "totalGuia": 2500.45,
                "totalizador": {"vlTotal": 2500.45, "vlJuros": 0, "vlMulta": 0, "vlEncargos": 0},
            }
        ]
    }

    bot._ao_receber_resposta(resp_lista)
    bot._ao_receber_resposta(resp_v2)

    assert bot._extrair_valor_via_api("11/2026") == 2500.45


def test_verificar_debitos_em_aberto_vencidos_identifica_mes_anterior_e_guia(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    bot._cache_api_competencias = [
        {"competencia": "202611", "status": "Aberta", "vlTotal": 1000.00},
        {"competencia": "202610", "status": "Aberta", "vlTotal": 1250.80},
        {"competencia": "202609", "status": "Aberta", "vlTotal": 890.10},
    ]
    bot._cache_api_guia_v2 = {
        "202610": {
            "agrupamentos": [{
                "tipo": "Mensal",
                "pagamentoAte": "2026-11-20",
                "totalGuia": 1250.80,
                "totalizador": {"vlTotal": 1250.80, "vlJuros": 15.20, "vlMulta": 35.60, "vlEncargos": 0},
                "guiaExistente": None,
                "temGuiasRelacionadas": False,
            }]
        },
        "202609": {
            "agrupamentos": [{
                "tipo": "Rescisoria",
                "pagamentoAte": "2026-10-15",
                "totalGuia": 890.10,
                "totalizador": {"vlTotal": 890.10, "vlJuros": 20.00, "vlMulta": 10.00, "vlEncargos": 5.00},
                "guiaExistente": {"numero": "2026090000123456-1"},
                "temGuiasRelacionadas": True,
            }]
        },
    }

    pendencias = bot.verificar_debitos_em_aberto_vencidos("11/2026", hoje=date(2026, 12, 8))

    assert len(pendencias) == 2
    assert pendencias[0]["competencia"] == "10/2026"
    assert pendencias[0]["situacao"] == "VENCIDO (Sem Guia Emitida)"
    assert pendencias[0]["juros_multa"] == 50.80

    assert pendencias[1]["competencia"] == "09/2026"
    assert pendencias[1]["situacao"] == "VENCIDO (Guia Aguardando Pagamento)"
    assert pendencias[1]["guia_existente"] == "2026090000123456-1"
    assert pendencias[1]["juros_multa"] == 35.00


def test_verificar_debitos_ignora_competencia_atual_mm_aaaa_e_valores_zerados(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    bot._cache_api_competencias = [
        {"competencia": "11/2026", "status": "Aberta", "vlTotal": 0.0},
        {"competencia": "10/2026", "status": "Aberta", "vlTotal": 0.0},
        {"competencia": "09/2026", "status": "Aberta", "vlTotal": 500.0},
    ]
    bot._cache_api_guia_v2 = {
        "202610": {"agrupamentos": []},
        "202609": {
            "agrupamentos": [{
                "tipo": "Mensal",
                "pagamentoAte": "2026-10-20",
                "totalGuia": 500.0,
                "totalizador": {"vlTotal": 500.0, "vlJuros": 10.0, "vlMulta": 5.0, "vlEncargos": 0.0},
                "guiaExistente": None,
                "temGuiasRelacionadas": False,
            }]
        },
    }

    pendencias = bot.verificar_debitos_em_aberto_vencidos("11/2026", hoje=date(2026, 12, 8))

    assert len(pendencias) == 1
    assert pendencias[0]["competencia"] == "09/2026"
    assert pendencias[0]["valor_total"] == 500.0


def test_verificar_debitos_sem_competencia_referencia_usa_data_atual(tmp_path: Path):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    bot._cache_api_competencias = [
        {"competencia": "12/2026", "status": "Aberta", "vlTotal": 1000.0},
        {"competencia": "11/2026", "status": "Aberta", "vlTotal": 800.0},
    ]
    bot._cache_api_guia_v2 = {
        "202612": {
            "agrupamentos": [{
                "tipo": "Mensal",
                "pagamentoAte": "2026-12-20",
                "totalGuia": 1000.0,
                "totalizador": {"vlTotal": 1000.0, "vlJuros": 0, "vlMulta": 0, "vlEncargos": 0},
            }]
        },
        "202611": {
            "agrupamentos": [{
                "tipo": "Mensal",
                "pagamentoAte": "2026-12-05",
                "totalGuia": 800.0,
                "totalizador": {"vlTotal": 800.0, "vlJuros": 10.0, "vlMulta": 5.0, "vlEncargos": 0},
            }]
        },
    }

    # Em 08/12/2026 sem informar mês: 12/2026 vence 20/12 (não entra), 11/2026 venceu 05/12 (entra!)
    pendencias = bot.verificar_debitos_em_aberto_vencidos("", hoje=date(2026, 12, 8))
    assert len(pendencias) == 1
    assert pendencias[0]["competencia"] == "11/2026"
    assert pendencias[0]["situacao"] == "VENCIDO (Sem Guia Emitida)"


def test_obter_detalhe_guia_v2_envia_query_params_obrigatorios_e_alerta_notificacao(tmp_path: Path, monkeypatch):
    bot = FGTSDigitalBot(_criar_page_mock(), tmp_path)
    urls_chamadas = []

    def fake_api(url: str):
        urls_chamadas.append(url)
        if url == "/cobranca/api/guia-rapida/":
            return [{"id": "202610", "competencia": "10/2026", "status": "Aberta", "vlTotal": 0.0}]
        if url.startswith("/cobranca/api/guia-rapida/v2/202610"):
            return {
                "agrupamentos": [{
                    "tipo": "Mensal",
                    "pagamentoAte": "19/11/2026",
                    "totalGuia": 1500.0,
                    "totalizador": {"vlTotal": 1500.0, "vlJuros": 0, "vlMulta": 0, "vlEncargos": 0},
                }]
            }
        if url == "/cobranca/api/folha/verificar-notificacao-debito":
            return True
        if url == "/cobranca/api/folha/verificar-consignados-vencidos":
            return False
        return None

    monkeypatch.setattr(bot, "_consultar_api_json", fake_api)
    pendencias = bot.verificar_debitos_em_aberto_vencidos("", hoje=date(2026, 12, 8))

    assert "/cobranca/api/guia-rapida/v2/202610?mensal=true&rescisorio=true&processoTrabalhista=true&consignado=true" in urls_chamadas
    assert len(pendencias) == 2
    assert pendencias[0]["competencia"] == "10/2026"
    assert pendencias[0]["valor_total"] == 1500.0
    assert pendencias[1]["tipo"] == "Notificação de Débito"


def test_gerar_relatorio_vencidos_cria_planilha_apenas_quando_ha_pendencias(tmp_path: Path):
    assert ExcelManager.gerar_relatorio_vencidos([{"cnpj": "12345678000190", "pendencias_vencidas": []}], tmp_path, "11/2026") is None

    resultados = [{
        "cnpj": "12345678000190",
        "cnpj_formatado": "12.345.678/0001-90",
        "razao_social": "Empresa Alfa Ltda",
        "pendencias_vencidas": [{
            "competencia": "10/2026",
            "tipo": "Mensal",
            "vencimento": "20/11/2026",
            "valor_total": 1250.80,
            "juros_multa": 50.80,
            "situacao": "VENCIDO (Sem Guia Emitida)",
            "guia_existente": "",
        }],
    }]

    arquivo = ExcelManager.gerar_relatorio_vencidos(resultados, tmp_path, "11/2026")
    assert arquivo is not None
    assert arquivo.exists()
    assert arquivo.name.startswith("PENDENCIAS_FGTS_VENCIDOS_11-2026_")

    wb = load_workbook(arquivo)
    ws = wb.active
    assert ws.cell(row=2, column=1).value == "12.345.678/0001-90"
    assert ws.cell(row=2, column=3).value == "10/2026"
    assert ws.cell(row=2, column=6).value == 1250.80
    assert ws.cell(row=2, column=8).value == "VENCIDO (Sem Guia Emitida)"
