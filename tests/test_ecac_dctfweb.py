"""
Testes unitários do módulo INSS / DCTFWeb (parser de Tributos Federais, regras de prazo/MAED
e fluxo de lote/travas do DCTFWebBot). Usa exclusivamente dados fictícios (LGPD).
"""

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

from src.modules.ecac_dctfweb.bot import DCTFWebBot
from src.modules.ecac_dctfweb.regras_prazo import (
    avaliar_situacao_prazo_e_maed,
    calcular_prazo_dctfweb,
    periodo_mes_para_filtro,
    ultimo_dia_util_mes,
)
from src.modules.folha_relatorio.parser_tributos_federais import (
    TributosFederaisParser,
    converter_decimal_br,
    documentos_equivalentes,
)


def test_converter_decimal_br():
    assert converter_decimal_br("17.905,89") == Decimal("17905.89")
    assert converter_decimal_br("0,00") == Decimal("0.00")
    assert converter_decimal_br("") == Decimal("0.00")


def test_documentos_equivalentes_cnpj_e_cpf_com_zeros():
    assert documentos_equivalentes("11.222.333/0001-44", "11222333000144") is True
    assert documentos_equivalentes("996.305.913-91", "000.996.305-91") is True
    assert documentos_equivalentes("996.305.913-91", "00099630591391") is True
    assert documentos_equivalentes("00099630591391", "000.996.305-91") is True
    assert documentos_equivalentes("11.222.333/0001-44", "99.888.777/0001-66") is False


def test_parser_tributos_federais_layout_pypdf_crystal_reports():
    texto = """
    1/1
    APURAÇÃO DE TRIBUTOS FEDERAIS
    CNPJ: 11.222.333/0001-81
    901 - EMPRESA FICTICIA MODELO LTDAEmpresa:
    Competência: 11/2026
    0,00 202,62 6.465,19 0,00 0,00INSS Segurados Folha 6.667,81
    0,00 0,00 966,52 0,00 13.517,00INSS Empresa e RAT Folha 14.483,52
    0,00 0,00 0,00 0,00 3.318,81INSS Terceiros Folha 3.318,81
    0,00 0,00 0,00 0,00 1.070,08IRRF Folha 1.070,08
    Total saldo à recolher: 17.905,89
    """
    item = TributosFederaisParser.parse_texto_pagina(texto)
    assert item is not None
    assert item["razao_social"] == "901 - EMPRESA FICTICIA MODELO LTDA"
    assert item["inss_segurados"] == 0.00
    assert item["inss_empresa_rat"] == 13517.00
    assert item["inss_terceiros"] == 3318.81
    assert item["irrf_folha"] == 1070.08
    assert item["total_geral"] == 17905.89


def test_parser_tributos_federais_pagina_com_inss_e_irrf():
    texto = """
    1/1
    APURAÇÃO DE TRIBUTOS FEDERAIS
    Cálculo: Folha Mensal 16:00:00
    CNPJ: 11.222.333/0001-81
    Empresa: 900 - EMPRESA TESTE FICTICIA LTDA
    Competência: 11/2026
    Encargos Valor (-)Compensação DCOMP (-)Salário Família (-)Salário Maternidade (-)Retenções Saldo a recolher
    INSS Segurados Folha 1.000,00 0,00 100,00 0,00 0,00 900,00
    INSS Empresa e RAT Folha 2.000,00 0,00 0,00 0,00 0,00 2.000,00
    INSS Terceiros Folha 500,00 0,00 0,00 0,00 0,00 500,00
    IRRF Folha 150,25 0,00 0,00 0,00 0,00 150,25
    Total saldo à recolher: 3.550,25
    """
    assert TributosFederaisParser.eh_relatorio_tributos_federais(texto) is True
    item = TributosFederaisParser.parse_texto_pagina(texto)
    assert item is not None
    assert item["tipo_doc"] == "CNPJ"
    assert item["documento_limpo"] == "11222333000181"
    assert item["competencia"] == "11/2026"
    assert item["inss_segurados"] == 900.00
    assert item["inss_empresa_rat"] == 2000.00
    assert item["inss_terceiros"] == 500.00
    assert item["inss_total"] == 3400.00
    assert item["irrf_folha"] == 150.25
    assert item["total_geral"] == 3550.25


def test_calculo_prazos_dctfweb():
    # Dezembro/2026 -> Janeiro/2027 (31/01/2027 é domingo -> último dia útil = 29/01/2027)
    assert ultimo_dia_util_mes(2027, 1) == date(2027, 1, 29)
    assert calcular_prazo_dctfweb("12/2026", "ultimo_dia_util") == date(2027, 1, 29)
    assert calcular_prazo_dctfweb("11/2026", "dia_15") == date(2026, 12, 15)
    assert periodo_mes_para_filtro("11/2026") == ("01/11/2026", "30/11/2026")


def test_avaliar_situacao_prazo_e_maed():
    # 1. Ativa transmitida no prazo
    r1 = avaliar_situacao_prazo_e_maed("11/2026", "Ativa", "08/12/2026 10:00:00", modo_prazo="dia_15")
    assert r1["transmitida"] is True
    assert r1["tem_maed"] is False
    assert r1["status_prazo"] == "NO_PRAZO"

    # 2. Em andamento após dia 15 -> risco de MAED
    r2 = avaliar_situacao_prazo_e_maed(
        "11/2026", "Em andamento", "", modo_prazo="dia_15", hoje=date(2026, 12, 16)
    )
    assert r2["transmitida"] is False
    assert r2["status_prazo"] == "ATRASADA_NAO_TRANSMITIDA"

    # 3. Menção explícita a MAED na linha/ações
    r3 = avaliar_situacao_prazo_e_maed(
        "11/2026",
        "Ativa",
        "10/12/2026 10:00:00",
        acoes_linha=[{"title": "Visualizar Notificação MAED", "id": "lkbMaed"}],
    )
    assert r3["tem_maed"] is True
    assert r3["status_prazo"] == "COM_MAED"


def test_dctfweb_bot_processar_lote_travas_e_emissao(tmp_path: Path):
    page = MagicMock()
    bot = DCTFWebBot(page=page, output_base_dir=tmp_path)
    bot.dctf_page = page

    linhas_simuladas = [
        {
            "indice": 0,
            "tipo_ni": "CNPJ",
            "ni": "11.222.333/0001-81",
            "periodo": "11/2026",
            "data_transmissao": "08/12/2026 12:00:00",
            "categoria": "Geral",
            "origem": "eSocial",
            "tipo": "Original",
            "situacao": "Ativa",
            "debito_apurado": "1.000,00",
            "saldo_a_pagar": "1.000,00",
            "texto_linha": "CNPJ 11.222.333/0001-81 Ativa 1.000,00",
            "chk_guia_id": "chk_0",
            "btn_recibo_id": "",
            "btn_extrato_id": "",
            "acoes": [],
        },
        {
            "indice": 1,
            "tipo_ni": "CNPJ",
            "ni": "22.333.444/0001-92",
            "periodo": "11/2026",
            "data_transmissao": "08/12/2026 12:00:00",
            "categoria": "Geral",
            "origem": "eSocial, REINF RET",
            "tipo": "Retificadora",
            "situacao": "Ativa",
            "debito_apurado": "518,16",
            "saldo_a_pagar": "518,16",
            "texto_linha": "CNPJ 22.333.444/0001-92 Ativa 518,16",
            "chk_guia_id": "chk_1",
            "btn_recibo_id": "",
            "btn_extrato_id": "",
            "acoes": [],
        },
        {
            "indice": 2,
            "tipo_ni": "CNPJ",
            "ni": "33.444.555/0001-03",
            "periodo": "11/2026",
            "data_transmissao": "",
            "categoria": "Geral",
            "origem": "eSocial",
            "tipo": "Original",
            "situacao": "Em andamento",
            "debito_apurado": "800,00",
            "saldo_a_pagar": "800,00",
            "texto_linha": "CNPJ 33.444.555/0001-03 Em andamento",
            "chk_guia_id": "",
            "btn_recibo_id": "",
            "btn_extrato_id": "",
            "acoes": [],
        },
    ]

    bot._pesquisar_lote = MagicMock(return_value=linhas_simuladas)
    darf_fake = tmp_path / "DARF.pdf"
    darf_fake.write_bytes(b"%PDF-1.4 fake")
    bot._baixar_darf_linha = MagicMock(return_value=darf_fake)

    empresas = [
        {"documento_limpo": "11222333000181", "razao_social": "EMP OK", "valor_esperado": 1000.00},
        {"documento_limpo": "22333444000192", "razao_social": "EMP REINF", "valor_esperado": 500.00},
        {"documento_limpo": "33444555000103", "razao_social": "EMP PEND", "valor_esperado": 800.00},
    ]

    resultados = bot.processar_lote(empresas, "11/2026", apenas_conferir=False)
    assert len(resultados) == 3
    assert resultados[0]["status"] == "SUCESSO"
    assert resultados[0]["tem_reinf"] == "Não"
    assert resultados[1]["status"] == "DIVERGENCIA_VALOR"
    assert resultados[1]["tem_reinf"] == "Sim"
    assert "REINF RET" in resultados[1]["detalhes"]
    assert resultados[2]["status"] == "PENDENTE_TRANSMISSAO"
    # Só baixou DARF para a empresa que bateu e estava Ativa
    bot._baixar_darf_linha.assert_called_once()


def test_gerar_relatorio_inss_colunas_autoajustadas_e_conferencia(tmp_path):
    import openpyxl
    from src.core.excel_manager import ExcelManager

    resultados = [
        {
            "cnpj": "11.222.333/0001-81",
            "razao_social": "EMPRESA EXEMPLO COM NOME BEM LONGO LTDA",
            "competencia": "11/2026",
            "valor_folha": 1000.0,
            "valor_portal": 1000.0,
            "situacao_dctf": "Ativa",
            "data_transmissao": "08/12/2026",
            "origem": "eSocial",
            "tem_reinf": "Não",
            "tem_maed": False,
            "alerta_prazo": "Transmitida no prazo",
            "status": "SUCESSO",
            "detalhes": "Conferido no centavo",
            "guia_baixada": "DARF.pdf",
        },
        {
            "cnpj": "22.333.444/0001-92",
            "razao_social": "EMPRESA DIVERGENTE LTDA",
            "competencia": "11/2026",
            "valor_folha": 500.0,
            "valor_portal": 518.16,
            "situacao_dctf": "Ativa",
            "data_transmissao": "08/12/2026",
            "origem": "eSocial, REINF RET",
            "tem_reinf": "Sim",
            "tem_maed": False,
            "alerta_prazo": "Transmitida no prazo",
            "status": "DIVERGENCIA_VALOR",
            "detalhes": "Divergência Folha vs DCTFWeb | Cruzamento: IRRF Folha",
            "guia_baixada": "",
            "cruzamento_itens": [
                {
                    "grupo": "Segurados",
                    "origem": "Folha x DCTFWeb",
                    "valor_folha": 500.0,
                    "valor_portal": 500.0,
                    "diferenca": 0.0,
                    "situacao": "OK (Bateu)",
                },
                {
                    "grupo": "1708-06 IRRF PJ",
                    "origem": "Extra DCTFWeb / Reinf",
                    "valor_folha": 0.0,
                    "valor_portal": 18.16,
                    "diferenca": 18.16,
                    "situacao": "Extra Reinf / Outros",
                },
            ],
        },
    ]

    arq = ExcelManager.gerar_relatorio_inss(resultados, tmp_path / "Relatorio_INSS.xlsx")
    assert arq.exists()

    wb = openpyxl.load_workbook(arq)
    assert wb.sheetnames == ["Resumo Empresas", "Cruzamento por Rubrica"]
    ws = wb["Resumo Empresas"]
    headers = [ws.cell(row=1, column=i).value for i in range(1, ws.max_column + 1)]
    idx_portal = headers.index("Valor Portal")
    assert headers[idx_portal + 1] == "Conferência Valores"
    assert ws.cell(row=2, column=idx_portal + 2).value == "OK (Conferido)"
    assert ws.cell(row=3, column=idx_portal + 2).value == "Divergente"
    # Nenhuma coluna deve ficar imprensada (< 14)
    for col_letter, dim in ws.column_dimensions.items():
        assert dim.width >= 14

    ws2 = wb["Cruzamento por Rubrica"]
    assert ws2.max_row == 4
    assert ws2.cell(row=3, column=3).value == "Segurados"
    assert ws2.cell(row=4, column=3).value == "1708-06 IRRF PJ"
