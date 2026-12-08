"""
Seletores CSS/DOM mapeados em 08/12/2026 no portal e-CAC e na aplicação DCTFWeb (v2.0.0.812).
Ver docs/ecac-mapa-do-portal.md.
"""

# URLs principais
URL_ECAC_LOGIN = "https://cav.receita.fazenda.gov.br/autenticacao/login"
URL_ECAC_HOME = "https://cav.receita.fazenda.gov.br/ecac/"
URL_DCTFWEB_DEFAULT = "https://dctfweb.cav.receita.fazenda.gov.br/aplicacoesweb/DCTFWeb/Default.aspx"
URL_DCTFWEB_LISTA = "https://dctfweb.cav.receita.fazenda.gov.br/AplicacoesWeb/DCTFWeb/Paginas/ListaDctfs.aspx"

# Login e-CAC / Gov.br
BTN_ECAC_GOVBR = 'input[alt="Acesso Gov BR"]'
BTN_GOVBR_CERTIFICADO = '#login-certificate, button:has-text("Seu certificado digital")'

# Hub e-CAC
HEADER_CABECALHO = "#cabecalho"
BTN_SAIR_SEGURANCA = "a#sairSeguranca"
BTN_PERFIL_ECAC = "a#btnPerfil"
DIALOG_CLOSE_VISIVEL = ".ui-dialog-titlebar-close:visible"
LINK_DCTFWEB = 'a:has-text("Assinar e Transmitir DCTFWeb")'

# Captcha de entrada da DCTFWeb
DCTF_BTN_PROSSEGUIR_CAPTCHA = "#ctl00_cphConteudo_btnProsseguir"

# Tela ListaDctfs.aspx
CHK_LISTAR_OUTORGANTES = "#ctl00_cphConteudo_chkListarOutorgantes"
DDL_OUTORGANTES = "#ctl00_cphConteudo_ddlOutorgantes"
TXT_DATA_INICIO = "#txtDataInicio"
TXT_DATA_FINAL = "#txtDataFinal"
TXT_DATA_TRANSMISSAO_INICIAL = "#txtDataTransmissaoInicial"
TXT_DATA_TRANSMISSAO_FINAL = "#txtDataTransmissaoFinal"
DDL_CATEGORIA = "#ctl00_cphConteudo_ddlCategoriaDeclaracao"
DDL_SITUACAO = "#ctl00_cphConteudo_ddlSituacaoDeclaracao"
BTN_PESQUISAR = "#ctl00_cphConteudo_btnFiltar"
OVERLAY_PROCESSAMENTO = "#ImageProcessamento"

# Tabela de declarações
TABELA_DCTFS = "#ctl00_cphConteudo_tabelaListagemDctf_GridViewDctfs"
BTN_EMITIR_GUIA_LOTE = "#ctl00_cphConteudo_lnkEmitirGuiaPagamento"

# Botões por linha (sufixos WebForms)
SUFIXO_CHK_GUIA = "_chkGuiaPagamento"
SUFIXO_VISUALIZAR_DCTF = "_lbkVisualizarDctf"
SUFIXO_VISUALIZAR_RECIBO = "_lkbVisualizarRecibo"
SUFIXO_VISUALIZAR_EXTRATO = "_lkbVisualizarExtratoProcessamento"

# Tela interna Visualizar (VinculacoesCompleta.aspx)
TABELA_VINCULACOES = "#cphConteudo_TabelaVinculacoesDARF_GridViewVinculacoes"
BTN_EMITIR_DARF_INTEGRAL = "#LinkEmitirDARFIntegral"
BTN_VOLTAR_VISUALIZAR = "#cphConteudo_LinkRetornar"
