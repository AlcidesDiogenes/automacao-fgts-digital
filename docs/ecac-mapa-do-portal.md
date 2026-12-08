# e-CAC e DCTFWeb — Mapa Completo do Portal (INSS / Previdenciário)

> Levantamento realizado em **08/12/2026** por varredura **somente leitura** no portal real do e-CAC e na aplicação DCTFWeb (`Versão APP: 2.0.0.812`), utilizando Google Chrome nativo via CDP (porta `9222`). Nenhuma declaração foi transmitida, retificada ou excluída, e nenhum DARF foi emitido durante o mapeamento. Este documento não contém dados reais de clientes (LGPD).
>
> O portal da Receita Federal pode mudar sem aviso. Conferir os seletores antes de alterações futuras.

## Sumário

- [1. Autenticação e Regras de Sessão](#1-autenticação-e-regras-de-sessão)
- [2. Hub Principal do e-CAC](#2-hub-principal-do-e-cac)
- [3. Troca de Perfil por Procuração no e-CAC](#3-troca-de-perfil-por-procuração-no-ecac)
- [4. Acesso à DCTFWeb e Captcha de Entrada](#4-acesso-à-dctfweb-e-captcha-de-entrada)
- [5. Tela Principal da DCTFWeb (`ListaDctfs.aspx`)](#5-tela-principal-da-dctfweb-listadctfsaspx)
- [6. Descoberta-Chave: Consulta Unificada de Outorgantes](#6-descoberta-chave-consulta-unificada-de-outorgantes)
- [7. Tabela de Declarações e Ações Disponíveis](#7-tabela-de-declarações-e-ações-disponíveis)
- [8. Comportamentos Não Óbvios e Travas de Segurança](#8-comportamentos-não-óbvios-e-travas-de-segurança)

---

## 1. Autenticação e Regras de Sessão

| Etapa / URL | Elemento / Comportamento | Observação |
| :--- | :--- | :--- |
| Entrada (`https://cav.receita.fazenda.gov.br/autenticacao/login`) | `input[alt="Acesso Gov BR"]` (`onclick="validarHcaptcha('govBr')"`) | Usa **hCaptcha invisível** (`size=invisible`). Com Chrome nativo + perfil persistente, normalmente redireciona sem desafio visual; se houver muitas tentativas seguidas, abre desafio `400x600` para resolução humana. |
| Gov.br (`https://sso.acesso.gov.br/login?client_id=cav.receita.fazenda.gov.br...`) | `#login-certificate` / `button:has-text("Seu certificado digital")` | Autenticação via certificado digital instalado no Windows (`--auto-select-certificate-for-urls` recomendado para `acesso.gov.br`). |
| **Erro `93003`** (`.../autenticacao/Error/Erro/93003`) | *"Você atingiu o número máximo de dispositivos conectados simultaneamente com esta conta."* | O e-CAC **limita sessões simultâneas** do mesmo certificado/conta. É necessário clicar em **"Sair com Segurança"** em outro dispositivo ou aguardar expiração. |
| **Erro `4005`** (`.../autenticacao/Error/erroLinux?Cod=4005`) | `ERRO_BANCO_CONEXAO` | Instabilidade intermitente do backend da Receita Federal ao navegar/paginar. Tratar com retentativa voltando à URL da DCTFWeb ou ao hub `/ecac/`. |
| Encerramento limpo | `a#sairSeguranca` (`href="/autenticacao/Login/Logout"`) | Recomendado oferecer opção ao fim do lote quando o certificado for compartilhado no escritório. |

---

## 2. Hub Principal do e-CAC

URL base após login: `https://cav.receita.fazenda.gov.br/ecac/`

### Barra Superior (`#cabecalho`)
- **Identificação do titular logado:** `#cabecalho` exibe `Titular (Acesso GOV.BR por Certificado): <CPF> - <NOME>`.
- **Botão de troca de perfil:** `a#btnPerfil` (`Alterar perfil de acesso`).
- **Logout seguro:** `a#sairSeguranca` (`Sair com Segurança`).
- **Atenção a modais bloqueadores:** Ao abrir dialogs jQuery UI, o e-CAC cria `<div class="ui-widget-overlay"></div>` interceptando cliques; fechar com `.ui-dialog-titlebar-close:visible` antes de navegar.

### Grupos do Menu Principal (`a[id^="hdrTabPanel"]`)
- **Autorizações de Acesso (Procurações)** (`#hdrTabPanel302`)
- **Cadastros** (`#hdrTabPanel198`) — CAEPF, CNO, CNPJ, CPF
- **Certidões e Situação Fiscal** (`#hdrTabPanel271`)
- **Cobrança e Fiscalização** (`#hdrTabPanel218`)
- **Declarações e Demonstrativos** (`#hdrTabPanel214`) — contém **`Assinar e Transmitir DCTFWeb`**
- **Dívida Ativa da União** (`#hdrTabPanel255`)
- **Legislação e Processo** (`#hdrTabPanel295`)
- **Pagamentos e Parcelamentos** (`#hdrTabPanel259`) — contém *Consultar Extrato de Contribuições Previdenciárias* (`Aplicacao.aspx?id=10045&origem=menu`), *Comprovante de Pagamento* (`servicos.receitafederal.gov.br/servico/pagamentos`), *Parcelamento Simplificado Previdenciário*
- **PRONAMPE** (`#hdrTabPanel329`)
- **Regimes e Registros Especiais** (`#hdrTabPanel298`)
- **Restituição e Compensação** (`#hdrTabPanel263`)
- **Outros** (`#hdrTabPanel272`)

---

## 3. Troca de Perfil por Procuração no e-CAC

Ao clicar em `a#btnPerfil`, abre o modal `#perfilAcesso` com 3 opções:

| Opção no Modal | Input de Documento | Campos Ocultos | Botão |
| :--- | :--- | :--- | :--- |
| Responsável Legal do CNPJ perante a RFB | `input#txtNIPapel` (`class="cnpj textbox"`) | `TipoPapel=2`, `TipoNIPapel=2` | `input.submit[value="Alterar"]` |
| Procurador de pessoa física - CPF | `input#txtNIPapel1` (`class="cpf textbox numerico"`) | `TipoPapel=3`, `TipoNIPapel=1` | `input.submit[value="Alterar"]` |
| Procurador de pessoa jurídica - CNPJ | `input#txtNIPapel2` (`class="cnpj textbox"`) | `TipoPapel=3`, `TipoNIPapel=2` | `input.submit[value="Alterar"]` |

> **Nota:** Para a **DCTFWeb**, não é obrigatório trocar de perfil no e-CAC empresa por empresa (ver [Seção 6](#6-descoberta-chave-consulta-unificada-de-outorgantes)).

---

## 4. Acesso à DCTFWeb e Captcha de Entrada

- Link no e-CAC: `a:has-text("Assinar e Transmitir DCTFWeb")` (`target="_blank"`).
- URL de destino: `https://dctfweb.cav.receita.fazenda.gov.br/aplicacoesweb/DCTFWeb/Default.aspx`.
- Abre em **nova aba** (`expect_page()`).
- Na **primeira entrada da sessão**, redireciona para:
  `https://dctfweb.cav.receita.fazenda.gov.br/AplicacoesWeb/DCTFWeb/Paginas/Captcha.aspx`
  - Contém widget **hCaptcha** (`frame=checkbox`) + botão **Prosseguir** (`#ctl00_cphConteudo_btnProsseguir`).
  - Após resolver **uma única vez**, redireciona para `Paginas/ListaDctfs.aspx` e **não solicita novo captcha** ao filtrar ou listar outorgantes.

---

## 5. Tela Principal da DCTFWeb (`ListaDctfs.aspx`)

URL: `https://dctfweb.cav.receita.fazenda.gov.br/AplicacoesWeb/DCTFWeb/Paginas/ListaDctfs.aspx`  
A aplicação é **ASP.NET WebForms** (usa `__doPostBack` e overlay de carregamento `#ImageProcessamento.modal-processando-backdrop`).

### Filtros Mapeados

| Campo | Seletor | Tipo / Valores |
| :--- | :--- | :--- |
| Listar declarações de outorgantes | `#ctl00_cphConteudo_chkListarOutorgantes` | `checkbox` |
| Seleção de Outorgantes (CPF/CNPJ) | `#ctl00_cphConteudo_ddlOutorgantes` | `select-multiple` (carregado após marcar o checkbox acima) |
| Período Apuração Inicial / Final | `#txtDataInicio` / `#txtDataFinal` | `text` (`dd/mm/aaaa`) |
| Data Transmissão Inicial / Final | `#txtDataTransmissaoInicial` / `#txtDataTransmissaoFinal` | `text` (`dd/mm/aaaa`) |
| Categoria Declaração | `#ctl00_cphConteudo_ddlCategoriaDeclaracao` | `select-multiple`: `13º Salário`, `13º Salário PF`, `Aferição`, `Espetáculo Desportivo`, `Geral`, `Geral PF`, `Reclamatória Trabalhista` |
| Situação Declaração | `#ctl00_cphConteudo_ddlSituacaoDeclaracao` | `select-multiple`: `Em andamento`, `Ativa`, `Excluída`, `Retificada` |
| Pesquisar | `#ctl00_cphConteudo_btnFiltar` | `a.btn.btn-success` (`__doPostBack`) |

---

## 6. Descoberta-Chave: Consulta Unificada de Outorgantes

Ao marcar `#ctl00_cphConteudo_chkListarOutorgantes` (*"Sou Procurador e desejo visualizar as declarações de meus outorgantes"*):
1. A página executa um postback rápido (`#ImageProcessamento` aparece durante a carga).
2. O `<select id="ctl00_cphConteudo_ddlOutorgantes">` é populado com **todos os CPFs e CNPJs com procuração ativa** (no formato `CNPJ - XX.XXX.XXX/XXXX-XX - RAZÃO SOCIAL` ou `CPF - XXX.XXX.XXX-XX - NOME`).
3. A tabela `#ctl00_cphConteudo_tabelaListagemDctf_GridViewDctfs` passa a listar as declarações de todos os outorgantes filtrados **na mesma tela, sem voltar ao e-CAC e sem novo captcha**.

---

## 7. Tabela de Declarações e Ações Disponíveis

Tabela principal: `#ctl00_cphConteudo_tabelaListagemDctf_GridViewDctfs`

**Colunas:**  
`Tipo NI` | `Número de Identificação` | `Período de Apuração` | `Data Transmissão` | `Categoria` | `Origem` | `Tipo` | `Situação` | `Débito Apurado` | `Saldo a Pagar` | `Serviços`

### Ações por Situação da Linha

| Situação | Controles na Linha | Uso no Robô |
| :--- | :--- | :--- |
| **`Ativa`** (com ou sem saldo) | `input[id$="_chkGuiaPagamento"]` (marca para guia em lote) | **Permitido** (quando houver Saldo a Pagar e bater com a folha) |
| **`Ativa`** | `a[id$="_lbkVisualizarDctf"]` (*Visualizar*) | **Permitido** (leitura / detalhamento) |
| **`Ativa`** | `a[id$="_lkbVisualizarRecibo"]` (*Visualizar Recibo*) | **Permitido** (download de recibo) |
| **`Ativa`** | `a[id$="_lkbVisualizarExtratoProcessamento"]` (*Visualizar Extrato de Processamento*) | **Permitido** (download de extrato) |
| **`Ativa`** | `a[id$="_lkbRetificar"]` (*Retificar*) | **PROIBIDO clicar automaticamente** |
| **`Em andamento`** | `input[id$="_chkDeclaracaoATransmitir"]`, `a[id$="_lkbEditar"]`, `a[id$="_lkbTransmitir"]`, `a[id$="_lkbTransmitirEAssina"]` | **PROIBIDO transmitir automaticamente** (apenas sinalizar no relatório como *"Não transmitida / Em andamento"*) |

### Ações em Lote no Rodapé da Tela
- **Emitir Guia em Lote:** `#ctl00_cphConteudo_lnkEmitirGuiaPagamento` (associado ao endpoint `GuiaPagamento/DownloadVariasPdfGuiaPagamento.aspx` em `#ctl00_cphConteudo_ifr_pdf_guia_pagamento`).
- **Transmitir Em Lote** (`#ctl00_cphConteudo_lnkTransmitirEmLote`) e **Pagar Online** (`#ctl00_cphConteudo_lnkPagarOnline`): **nunca usar** automaticamente.

---

## 8. Tela Interna `Visualizar` (`VinculacoesCompleta.aspx`)

Ao clicar em `a[id$="_lbkVisualizarDctf"]` na listagem, abre `https://dctfweb.cav.receita.fazenda.gov.br/AplicacoesWeb/DCTFWeb/Paginas/ResumoVinculacoes/VinculacoesCompleta.aspx`.

- **Tabela de Detalhamento:** `#cphConteudo_TabelaVinculacoesDARF_GridViewVinculacoes`
  - Exibe `DÉBITOS APURADOS`, `CRÉDITOS VINCULADOS` (ex.: Salário-Família, Salário-Maternidade) e `SALDO A PAGAR` por código de receita:
    - `Total CONTRIBUIÇÃO PREVIDENCIÁRIA SEGURADOS` (`1082-01`, `1099-01`, etc.)
    - `Total CONTRIBUIÇÃO PREVIDENCIÁRIA PATRONAL` (`1138-01`, `1138-04`, `1646-01`, etc.)
    - `Total CONTRIBUIÇÃO PARA OUTRAS ENTIDADES E FUNDOS` (`1170-01`, `1176-01`, `1181-01`, `1184-01`, `1191-01`, `1196-01`, `1200-01`, etc.)
    - `Total IRRF` (`0561-07` para IRRF da folha; `1708-06` etc. quando há retenção da EFD-Reinf).
- **Botões Principais:**
  - Emitir DARF integral: `#LinkEmitirDARFIntegral` (*Emitir DARF*)
  - Voltar para a listagem: `#cphConteudo_LinkRetornar` (*Voltar*)
  - *Nunca usar automaticamente:* `#LinkPagarOnlineDARFIntegral`, `#cphConteudo_TabelaVinculacoesDARF_LinkAbaterPagamentosAnteriores`, `#cphConteudo_TabelaVinculacoesDARF_LinkAbaterDComp`.

---

## 9. Comportamentos Não Óbvios e Travas de Segurança

1. **Overlay de Processamento (`#ImageProcessamento`):** Qualquer postback em `ListaDctfs.aspx` exibe `<div id="ImageProcessamento" class="modal-processando-backdrop">`. O robô deve aguardar esse elemento ficar oculto antes do próximo clique, evitando `TimeoutError` por interceptação de clique.
2. **Conferência de Valor antes de Emitir DARF:** A própria tabela já exibe `Débito Apurado` e `Saldo a Pagar` na tela principal. O robô deve comparar `Saldo a Pagar` contra o valor de INSS do relatório da folha **antes** de marcar `_chkGuiaPagamento` ou emitir o DARF.
3. **Declaração `Em andamento`:** Se a competência estiver `Em andamento`, o robô **não** deve transmitir — apenas registrar na planilha/UI que a DCTFWeb ainda não foi transmitida.
4. **Sessão Única do Certificado (Erro `93003`):** Tratar explicitamente o código `93003` no login e disponibilizar opção de *"Sair com Segurança"* ao fim do lote.
5. **Paginação da Tabela:** Quando há mais de 13 registros, a paginação fica fora das linhas de dados em `#ctl00_cphConteudo_tabelaListagemDctf_paginacaoListagemDctf_rptPager_<idx>_lnkPage`. Alternativa mais rápida e sem paginação: selecionar em lotes menores (ex.: 10 CNPJs por vez) em `#ctl00_cphConteudo_ddlOutorgantes`.
6. **Formatação de CPF na Tabela:** CPFs de empregadores pessoa física (`Geral PF`) podem aparecer na tabela com zeros à esquerda (`000.XXX.XXX-XX`), embora em `ddlOutorgantes` apareçam com os 11 dígitos padrão. O cruzamento deve normalizar/comparar considerando essa máscara ou usar os últimos dígitos/raiz.
7. **Composição do Saldo a Pagar (`eSocial` + `EFD-Reinf`):** Na coluna `Origem`, declarações podem somar `eSocial` + `REINF CP` / `REINF RET`. Quando houver EFD-Reinf retida/cp, o `Saldo a Pagar` na DCTFWeb será maior que o `Total saldo à recolher` da folha — e a trava de conferência detecta essa diferença automaticamente.
8. **Voltar de `Visualizar` aciona `Captcha.aspx?manterFiltro=1`:** Ao clicar em `#cphConteudo_LinkRetornar` dentro de `VinculacoesCompleta.aspx`, o portal pode redirecionar para `Paginas/Captcha.aspx?manterFiltro=1`. Por isso, o robô deve **conferir e emitir direto na `ListaDctfs.aspx`** (usando `_chkGuiaPagamento` + `#ctl00_cphConteudo_lnkEmitirGuiaPagamento` / `DownloadVariasPdfGuiaPagamento.aspx`), evitando entrar e sair de `Visualizar` durante o lote.
