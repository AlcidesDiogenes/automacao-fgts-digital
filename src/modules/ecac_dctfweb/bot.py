"""
Robô de Automação do e-CAC / DCTFWeb (INSS e Tributos Federais).
Usa Chrome nativo via CDP (porta 9222), consulta unificada de outorgantes em lotes de até 10
empresas (evitando paginação e erro 4005), conferência decimal exata contra o relatório da folha,
verificação de transmissão/prazo/MAED e emissão segura de DARF e Recibo.
"""

import re
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from playwright.sync_api import Page

from src.modules.ecac_dctfweb import selectors as sel
from src.modules.ecac_dctfweb.regras_prazo import (
    avaliar_situacao_prazo_e_maed,
    periodo_mes_para_filtro,
)
from src.modules.fgts_digital.parser import sanitizar_nome_arquivo
from src.modules.folha_relatorio.parser_tributos_federais import (
    converter_decimal_br,
    documentos_equivalentes,
    formatar_documento,
    limpar_documento,
)
from src.utils.logger import logger


class DCTFWebBot:
    """Robô para conferência e emissão de DARF Previdenciário (INSS) na DCTFWeb via e-CAC."""

    TAMANHO_LOTE_OUTORGANTES = 10

    def __init__(self, page: Page, output_base_dir: Path):
        self.page = page
        self.output_base_dir = Path(output_base_dir)
        self.ecac_page: Optional[Page] = None
        self.dctf_page: Optional[Page] = None

    def _localizar_paginas(self) -> None:
        """Identifica abas abertas do e-CAC e da DCTFWeb no mesmo contexto do navegador."""
        context = self.page.context
        self.ecac_page = None
        self.dctf_page = None
        for pg in context.pages:
            url = (pg.url or "").lower()
            if "dctfweb.cav.receita.fazenda.gov.br" in url:
                self.dctf_page = pg
            elif "cav.receita.fazenda.gov.br" in url:
                self.ecac_page = pg

    def _verificar_erros_ecac(self, pg: Page) -> Optional[str]:
        """Detecta erros conhecidos do e-CAC (93003 sessão simultânea, 4005 banco)."""
        url = pg.url or ""
        if "Erro/93003" in url:
            return (
                "e-CAC bloqueou o acesso (Código 93003): limite de sessões simultâneas atingido "
                "para este certificado. Clique em 'Sair com Segurança' em outro dispositivo."
            )
        if "Cod=4005" in url or "erroLinux" in url:
            return "ERRO_4005: Instabilidade temporária do servidor da Receita (ERRO_BANCO_CONEXAO)."
        if "SessaoExpirada.aspx" in url:
            return "SESSAO_EXPIRADA: A sessão da DCTFWeb expirou (SessaoExpirada.aspx)."
        return None

    def _aguardar_saida_captcha(
        self,
        pg: Page,
        evento_parar: Optional[threading.Event] = None,
        timeout_segundos: int = 180,
    ) -> bool:
        """
        Aguarda o usuário resolver manualmente o hCaptcha quando a DCTFWeb exibir Captcha.aspx.
        Nunca resolve nem burla CAPTCHA automaticamente.
        """
        if "Captcha.aspx" not in (pg.url or ""):
            return True
        logger.warning(
            "DCTFWeb exibiu Paginas/Captcha.aspx. Resolva 'Sou humano' e clique em 'Prosseguir' "
            "na janela do Chrome..."
        )
        inicio = time.monotonic()
        while time.monotonic() - inicio < timeout_segundos:
            if evento_parar and evento_parar.is_set():
                return False
            try:
                pg.wait_for_timeout(1000)
            except Exception:
                time.sleep(1.0)
            if "ListaDctfs.aspx" in (pg.url or ""):
                logger.info("Captcha concluído pelo usuário. ListaDctfs.aspx carregada.")
                return True
        logger.error("Tempo esgotado aguardando resolução manual do Captcha.aspx na DCTFWeb.")
        return False

    @staticmethod
    def aguardar_login_sem_cdp(
        evento_parar: Optional[threading.Event] = None,
        timeout_segundos: int = 180,
    ) -> bool:
        """
        Monitora as abas do Chrome via HTTP (http://localhost:9222/json/list) SEM conectar
        WebSocket CDP durante o login no Gov.br — evita que o hCaptcha retorne FERL0010000.
        """
        import json
        import urllib.request

        inicio = time.monotonic()
        avisou_login = False
        while time.monotonic() - inicio < timeout_segundos:
            if evento_parar and evento_parar.is_set():
                return False
            try:
                with urllib.request.urlopen("http://localhost:9222/json/list", timeout=2.0) as resp:
                    abas = json.loads(resp.read().decode("utf-8", errors="ignore"))
            except Exception:
                time.sleep(1.0)
                continue

            urls = [(a.get("url") or "") for a in abas if a.get("type") == "page"]
            for u in urls:
                if "Erro/93003" in u:
                    logger.error(
                        "e-CAC bloqueou o acesso (Código 93003): limite de sessões simultâneas atingido "
                        "para este certificado. Clique em 'Sair com Segurança' em outro dispositivo."
                    )
                    return False
                low = u.lower()
                if "dctfweb.cav.receita.fazenda.gov.br" in low and "captcha.aspx" not in low:
                    return True
                if "cav.receita.fazenda.gov.br/ecac" in low and "autenticacao" not in low:
                    return True

            if not avisou_login:
                logger.info(
                    "Chrome aberto no e-CAC sem CDP anexado. Clique em 'Entrar com gov.br', "
                    "selecione o certificado e conclua o login..."
                )
                avisou_login = True
            time.sleep(1.0)

        logger.error("Timeout aguardando login no e-CAC.")
        return False

    def conectar(self, evento_parar: Optional[threading.Event] = None) -> bool:
        """
        Garante que a sessão autenticada do e-CAC e da DCTFWeb (ListaDctfs.aspx) esteja pronta.
        Reaproveita aba já aberta da DCTFWeb quando disponível.
        """
        self._localizar_paginas()

        # 1. Já existe aba da DCTFWeb aberta
        if self.dctf_page is not None:
            erro = self._verificar_erros_ecac(self.dctf_page)
            if erro:
                logger.warning(erro)
            elif "ListaDctfs.aspx" in (self.dctf_page.url or ""):
                logger.info("Sessão ativa da DCTFWeb detectada em aba aberta.")
                return True
            elif "Captcha.aspx" in (self.dctf_page.url or ""):
                return self._aguardar_saida_captcha(self.dctf_page, evento_parar)

        # 2. Abre/usa aba do e-CAC para entrar na DCTFWeb
        pg = self.ecac_page or self.page
        if "cav.receita.fazenda.gov.br" not in (pg.url or "").lower():
            pg.goto(sel.URL_ECAC_LOGIN, wait_until="domcontentloaded", timeout=30000)
            time.sleep(1.5)

        erro = self._verificar_erros_ecac(pg)
        if erro:
            logger.error(erro)
            return False

        # Se redirecionou para login, clica automaticamente em 'Entrar com gov.br' e 'Seu certificado digital'
        if "autenticacao/login" in (pg.url or "").lower():
            logger.info("Tela de login do e-CAC detectada. Aguardando scripts e clicando em 'Entrar com gov.br'...")
            try:
                pg.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                time.sleep(2.5)
            for tentativa_gov in range(2):
                try:
                    btn_gov = pg.locator(sel.BTN_ECAC_GOVBR).first
                    if btn_gov.is_visible(timeout=5000):
                        btn_gov.scroll_into_view_if_needed()
                        btn_gov.click()
                        time.sleep(3.5)
                except Exception as exc:
                    logger.warning(f"Tentativa {tentativa_gov + 1} de clicar em 'Entrar com gov.br': {exc}")
                if "autenticacao/login" not in (pg.url or "").lower():
                    break
                # Se um desafio visual do hCaptcha abriu (>100px), não clica de novo — aguarda humano
                tem_desafio = pg.evaluate(
                    "() => [...document.querySelectorAll('iframe')].some(f => (f.src||'').includes('hcaptcha') && f.getBoundingClientRect().height > 120)"
                )
                if tem_desafio:
                    break

            logger.info("Tela Gov.br aberta! Clique em 'Seu certificado digital' e selecione o certificado no Chrome...")
            inicio = time.monotonic()
            while time.monotonic() - inicio < 180:
                if evento_parar and evento_parar.is_set():
                    return False
                erro = self._verificar_erros_ecac(pg)
                if erro:
                    logger.error(erro)
                    return False
                url_atual = (pg.url or "").lower()
                if "cav.receita.fazenda.gov.br/ecac" in url_atual and "autenticacao" not in url_atual:
                    break
                time.sleep(1.0)
            else:
                logger.error("Timeout aguardando login no e-CAC.")
                return False

        self.ecac_page = pg

        # Fecha modais jQuery UI bloqueadores no e-CAC
        try:
            while pg.locator(sel.DIALOG_CLOSE_VISIVEL).count() > 0:
                pg.locator(sel.DIALOG_CLOSE_VISIVEL).first.click()
                time.sleep(0.3)
        except Exception:
            pass

        # Abre DCTFWeb em nova aba
        try:
            with pg.context.expect_page(timeout=20000) as nova_aba:
                pg.locator(sel.LINK_DCTFWEB).first.click()
            self.dctf_page = nova_aba.value
            self.dctf_page.wait_for_load_state("domcontentloaded", timeout=25000)
            time.sleep(0.5)
        except Exception as exc:
            logger.error(f"Falha ao abrir a DCTFWeb a partir do e-CAC: {exc}")
            return False

        if "Captcha.aspx" in (self.dctf_page.url or ""):
            return self._aguardar_saida_captcha(self.dctf_page, evento_parar)

        return "ListaDctfs.aspx" in (self.dctf_page.url or "")

    def _aguardar_processamento(self, timeout_ms: int = 25000) -> None:
        """Aguarda o overlay #ImageProcessamento do UpdatePanel sumir após postback AJAX."""
        pg = self.dctf_page
        assert pg is not None
        try:
            pg.locator(sel.OVERLAY_PROCESSAMENTO).wait_for(state="visible", timeout=1000)
        except Exception:
            pass
        try:
            pg.locator(sel.OVERLAY_PROCESSAMENTO).wait_for(state="hidden", timeout=timeout_ms)
        except Exception:
            pass
        time.sleep(0.25)

    def _garantir_outorgantes_habilitado(self) -> None:
        """Marca o checkbox 'Sou Procurador e desejo visualizar as declarações de meus outorgantes'."""
        pg = self.dctf_page
        assert pg is not None
        chk = pg.locator(sel.CHK_LISTAR_OUTORGANTES)
        if not chk.is_checked():
            chk.check(no_wait_after=True)
            self._aguardar_processamento()
            pg.wait_for_selector(sel.DDL_OUTORGANTES, state="attached", timeout=15000)

    def _pesquisar_lote(self, docs_lote: List[str], competencia: str) -> List[Dict[str, Any]]:
        """
        Seleciona até 10 documentos em #ctl00_cphConteudo_ddlOutorgantes, filtra a competência
        e extrai as linhas da tabela GridViewDctfs com suas ações disponíveis.
        """
        pg = self.dctf_page
        assert pg is not None
        dt_ini, dt_fim = periodo_mes_para_filtro(competencia)

        for tentativa in range(2):
            try:
                self._fechar_modais_bootbox()
                self._garantir_outorgantes_habilitado()
                pg.evaluate(
                    """(docs) => {
                        const limpa = (s) => (s || '').replace(/\\D/g, '');
                        const equiv = (optDigits, alvo) => {
                            if (!optDigits || !alvo) return false;
                            if (optDigits.includes(alvo)) return true;
                            const a = alvo.replace(/^0+/, '');
                            return a.length >= 8 && optDigits.includes(a);
                        };
                        const sel = document.querySelector('#ctl00_cphConteudo_ddlOutorgantes');
                        if (!sel) return 0;
                        let count = 0;
                        for (const opt of sel.options) {
                            const d = limpa(opt.text);
                            const ok = docs.some(alvo => equiv(d, alvo));
                            opt.selected = ok;
                            if (ok) count++;
                        }
                        if (window.jQuery && jQuery(sel).selectpicker) {
                            jQuery(sel).selectpicker('refresh');
                        }
                        return count;
                    }""",
                    docs_lote,
                )

                pg.locator(sel.TXT_DATA_INICIO).fill(dt_ini)
                pg.locator(sel.TXT_DATA_FINAL).fill(dt_fim)
                pg.locator(sel.TXT_DATA_TRANSMISSAO_INICIAL).fill("")
                pg.locator(sel.TXT_DATA_TRANSMISSAO_FINAL).fill("")
                pg.evaluate("() => { const d = document.getElementById('ui-datepicker-div'); if (d) d.style.display = 'none'; }")

                pg.locator(sel.BTN_PESQUISAR).click(no_wait_after=True)
                self._aguardar_processamento(timeout_ms=25000)

                erro = self._verificar_erros_ecac(pg)
                if erro and "ERRO_4005" in erro and tentativa == 0:
                    logger.warning("Erro 4005 ao pesquisar lote na DCTFWeb; tentando novamente...")
                    pg.goto(sel.URL_DCTFWEB_LISTA, wait_until="domcontentloaded", timeout=30000)
                    continue

                return self._extrair_linhas_tabela()
            except Exception as exc:
                if tentativa == 0:
                    logger.warning(f"Erro ao pesquisar lote ({exc}); tentando recarregar ListaDctfs...")
                    pg.goto(sel.URL_DCTFWEB_LISTA, wait_until="domcontentloaded", timeout=30000)
                else:
                    raise
        return []

    def _extrair_linhas_tabela(self) -> List[Dict[str, Any]]:
        """Extrai todas as linhas diretas da tabela #ctl00_cphConteudo_tabelaListagemDctf_GridViewDctfs."""
        pg = self.dctf_page
        assert pg is not None
        return pg.evaluate(
            """() => {
                const t = document.querySelector('#ctl00_cphConteudo_tabelaListagemDctf_GridViewDctfs');
                if (!t) return [];
                const trs = [...t.querySelectorAll(':scope > tbody > tr')].slice(1);
                return trs.map((r, idx) => {
                    const tds = [...r.querySelectorAll(':scope > td')];
                    if (tds.length < 10) return null;
                    const c = tds.map(td => td.innerText.trim().replace(/\\s+/g, ' '));
                    const chkGuia = r.querySelector('input[id$="_chkGuiaPagamento"]');
                    const btnVis = r.querySelector('a[id$="_lbkVisualizarDctf"]');
                    const btnRecibo = r.querySelector('a[id$="_lkbVisualizarRecibo"]');
                    const btnExtrato = r.querySelector('a[id$="_lkbVisualizarExtratoProcessamento"]');
                    const acoes = [...r.querySelectorAll('a, button, input')].map(a => ({
                        id: a.id || '',
                        title: a.title || '',
                        text: (a.innerText || a.value || '').trim()
                    }));
                    return {
                        indice: idx,
                        tipo_ni: c[0],
                        ni: c[1],
                        periodo: c[2],
                        data_transmissao: c[3],
                        categoria: c[4],
                        origem: c[5],
                        tipo: c[6],
                        situacao: c[7],
                        debito_apurado: c[8],
                        saldo_a_pagar: c[9],
                        texto_linha: r.innerText.trim().replace(/\\s+/g, ' '),
                        chk_guia_id: chkGuia ? chkGuia.id : '',
                        btn_visualizar_id: btnVis ? btnVis.id : '',
                        btn_recibo_id: btnRecibo ? btnRecibo.id : '',
                        btn_extrato_id: btnExtrato ? btnExtrato.id : '',
                        acoes
                    };
                }).filter(Boolean);
            }"""
        )

    def _fechar_modais_bootbox(self) -> None:
        """Fecha alertas Bootbox (ex.: 'Guias geradas com sucesso em arquivo .zip') na DCTFWeb."""
        pg = self.dctf_page
        if pg is None:
            return
        try:
            for _ in range(3):
                btn_ok = pg.locator(".bootbox.modal.in button.btn-primary:visible, .modal.in button:has-text('OK'):visible").first
                if btn_ok.count() > 0 and btn_ok.is_visible():
                    btn_ok.click()
                    try:
                        btn_ok.wait_for(state="hidden", timeout=1500)
                    except Exception:
                        time.sleep(0.15)
                else:
                    break
            # Remove eventual backdrop residual
            pg.evaluate(
                "() => { document.querySelectorAll('.modal-backdrop').forEach(e => e.remove()); document.body.classList.remove('modal-open'); }"
            )
        except Exception:
            pass

    def _encontrar_linha_por_documento(self, doc_limpo: str) -> Optional[Dict[str, Any]]:
        """Localiza dinamicamente na tabela atual a linha correspondente ao documento."""
        pg = self.dctf_page
        if pg is None:
            return None
        linhas = self._extrair_linhas_tabela()
        cand = [ln for ln in linhas if documentos_equivalentes(ln["ni"], doc_limpo)]
        cand_geral = [ln for ln in cand if "geral" in (ln.get("categoria") or "").lower()]
        return (cand_geral or cand or [None])[0]

    def _encontrar_chk_por_documento(self, doc_limpo: str) -> str:
        """Localiza dinamicamente na tabela atual o id do checkbox _chkGuiaPagamento do documento."""
        esc = self._encontrar_linha_por_documento(doc_limpo)
        return esc.get("chk_guia_id", "") if esc else ""

    def _baixar_darf_linha(
        self,
        chk_guia_id: str,
        pasta_destino: Path,
        nome_arquivo: str,
        doc_limpo: str = "",
        competencia: str = "",
    ) -> Optional[Path]:
        """Marca apenas o checkbox da linha, baixa o .zip/.pdf da DCTFWeb, extrai o PDF e fecha o modal."""
        import tempfile
        import zipfile

        pg = self.dctf_page
        assert pg is not None
        self._fechar_modais_bootbox()

        alvo_id = self._encontrar_chk_por_documento(doc_limpo) if doc_limpo else chk_guia_id
        if not alvo_id and doc_limpo and competencia:
            for tentativa_busca in range(2):
                self._pesquisar_lote([doc_limpo], competencia)
                alvo_id = self._encontrar_chk_por_documento(doc_limpo)
                if alvo_id:
                    break
                time.sleep(0.4)

        id_final = alvo_id if doc_limpo else chk_guia_id
        if not id_final:
            logger.warning(f"Checkbox de guia em lote não encontrado/disponível na DCTFWeb para {doc_limpo or chk_guia_id}.")
            return None

        marcou = pg.evaluate(
            """(idAlvo) => {
                let achou = false;
                for (const chk of document.querySelectorAll('input[id$="_chkGuiaPagamento"]')) {
                    const marcar = chk.id === idAlvo;
                    if (marcar) achou = true;
                    if (chk.checked !== marcar) chk.click();
                }
                return achou;
            }""",
            id_final,
        )
        if not marcou:
            logger.warning(f"Checkbox '{id_final}' não encontrado na tela para emissão do DARF.")
            return None
        time.sleep(0.1)
        pasta_destino.mkdir(parents=True, exist_ok=True)
        destino = pasta_destino / nome_arquivo

        try:
            with pg.expect_download(timeout=30000) as dl_info:
                pg.locator(sel.BTN_EMITIR_GUIA_LOTE).click(no_wait_after=True)
            download = dl_info.value
            with tempfile.NamedTemporaryFile(delete=False, suffix=".tmp") as tmp:
                tmp_path = Path(tmp.name)
            try:
                download.save_as(str(tmp_path))
                if zipfile.is_zipfile(tmp_path):
                    with zipfile.ZipFile(tmp_path, "r") as zf:
                        pdfs = [n for n in zf.namelist() if n.lower().endswith(".pdf")]
                        if not pdfs:
                            logger.error(f"ZIP baixado da DCTFWeb não contém PDF: {zf.namelist()}")
                            return None
                        destino.write_bytes(zf.read(pdfs[0]))
                else:
                    destino.write_bytes(tmp_path.read_bytes())
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.error(f"Falha ao baixar DARF ({nome_arquivo}): {exc}")
            return None
        finally:
            self._aguardar_processamento(timeout_ms=10000)
            self._fechar_modais_bootbox()
            try:
                pg.evaluate(
                    """(idAlvo) => {
                        const chk = document.getElementById(idAlvo);
                        if (chk && chk.checked) chk.click();
                    }""",
                    alvo_id or chk_guia_id,
                )
            except Exception:
                pass
        return destino if destino.exists() else None

    def _baixar_pdf_botao(self, btn_id: str, pasta_destino: Path, nome_arquivo: str) -> Optional[Path]:
        """Baixa PDF de Recibo ou Extrato de Processamento de uma linha Ativa."""
        if not btn_id:
            return None
        pg = self.dctf_page
        assert pg is not None
        pasta_destino.mkdir(parents=True, exist_ok=True)
        destino = pasta_destino / nome_arquivo
        with pg.expect_download(timeout=30000) as dl_info:
            pg.locator(f"#{btn_id}").click(no_wait_after=True)
        dl_info.value.save_as(str(destino))
        return destino if destino.exists() else None

    def _cruzar_rubricas_visualizar(
        self,
        btn_visualizar_id: str,
        emp: Dict[str, Any],
        doc_limpo: str = "",
        competencia: str = "",
    ) -> tuple:
        """
        Abre o 'Visualizar' (VinculacoesCompleta.aspx) para uma declaração divergente e cruza
        rubrica por rubrica (Segurados, Patronal/RAT, Terceiros, IRRF Folha 0561-07 vs códigos extras).
        Retorna (folha_bateu: bool, resumo: str).
        """
        if self.dctf_page is None:
            return False, ""
        pg = self.dctf_page
        try:
            alvo_vis = btn_visualizar_id
            if doc_limpo:
                linha_atual = self._encontrar_linha_por_documento(doc_limpo)
                if (not linha_atual or not linha_atual.get("btn_visualizar_id")) and competencia:
                    self._pesquisar_lote([doc_limpo], competencia)
                    linha_atual = self._encontrar_linha_por_documento(doc_limpo)
                if linha_atual and linha_atual.get("btn_visualizar_id"):
                    alvo_vis = linha_atual["btn_visualizar_id"]
            if not alvo_vis:
                return False, ""

            with pg.expect_navigation(wait_until="domcontentloaded", timeout=25000):
                pg.locator(f"#{alvo_vis}").click()
            time.sleep(0.8)

            linhas_vinc = pg.evaluate(
                """() => {
                    const t = document.querySelector('#cphConteudo_TabelaVinculacoesDARF_GridViewVinculacoes');
                    if (!t) return [];
                    return [...t.querySelectorAll(':scope > tbody > tr')].map(r =>
                        [...r.querySelectorAll(':scope > td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))
                    ).filter(c => c.length >= 2);
                }"""
            )
            seg_portal = Decimal("0.00")
            pat_portal = Decimal("0.00")
            terc_portal = Decimal("0.00")
            irrf_total_portal = Decimal("0.00")
            irrf_0561_portal: Optional[Decimal] = None
            extras = []
            for cols in linhas_vinc:
                rotulo = (cols[1] if len(cols) > 1 else cols[0]).upper()
                saldo_txt = cols[-1]
                val = converter_decimal_br(saldo_txt)
                if "TOTAL CONTRIBUIÇÃO PREVIDENCIÁRIA SEGURADOS" in rotulo or "TOTAL CONTRIBUICAO PREVIDENCIARIA SEGURADOS" in rotulo:
                    seg_portal = val
                elif "TOTAL CONTRIBUIÇÃO PREVIDENCIÁRIA PATRONAL" in rotulo or "TOTAL CONTRIBUICAO PREVIDENCIARIA PATRONAL" in rotulo:
                    pat_portal = val
                elif "TOTAL CONTRIBUIÇÃO PARA OUTRAS ENTIDADES" in rotulo or "TOTAL CONTRIBUICAO PARA OUTRAS ENTIDADES" in rotulo:
                    terc_portal = val
                elif rotulo.strip() == "TOTAL IRRF":
                    irrf_total_portal = val
                elif rotulo.startswith("0561-07"):
                    irrf_0561_portal = (irrf_0561_portal or Decimal("0.00")) + val
                elif re.match(r"^\d{4}-\d{2}\b", rotulo) and not rotulo.startswith(("1082-", "1099-", "1138-", "1646-", "1170-", "1176-", "1181-", "1184-", "1191-", "1196-", "1200-")):
                    if val > Decimal("0.00"):
                        extras.append(f"{rotulo[:45]}=R$ {val:.2f}")

            f_seg = Decimal(str(emp.get("inss_segurados", 0.0) or 0.0)).quantize(Decimal("0.01"))
            f_pat = Decimal(str(emp.get("inss_empresa_rat", 0.0) or 0.0)).quantize(Decimal("0.01"))
            f_terc = Decimal(str(emp.get("inss_terceiros", 0.0) or 0.0)).quantize(Decimal("0.01"))
            f_irrf = Decimal(str(emp.get("irrf_folha", 0.0) or 0.0)).quantize(Decimal("0.01"))
            irrf_folha_portal = irrf_0561_portal if irrf_0561_portal is not None else irrf_total_portal

            folha_bateu = (
                seg_portal == f_seg
                and pat_portal == f_pat
                and terc_portal == f_terc
                and irrf_folha_portal == f_irrf
            )

            partes = []
            itens_estruturados: List[Dict[str, Any]] = []
            for nome, f_v, p_v in (
                ("Segurados", f_seg, seg_portal),
                ("Patronal/RAT", f_pat, pat_portal),
                ("Terceiros", f_terc, terc_portal),
                ("IRRF Folha (0561-07)", f_irrf, irrf_folha_portal),
            ):
                d = p_v - f_v
                itens_estruturados.append({
                    "grupo": nome,
                    "origem": "Folha x DCTFWeb",
                    "valor_folha": float(f_v),
                    "valor_portal": float(p_v),
                    "diferenca": float(d),
                    "situacao": "OK (Bateu)" if d == Decimal("0.00") else "Divergente",
                })
                if d != Decimal("0.00"):
                    partes.append(f"{nome}: Folha R$ {f_v:.2f} vs DCTF R$ {p_v:.2f} ({d:+.2f})")
            for rotulo, val in (
                [(r["rotulo"], Decimal(str(r["valor_centavos"])) / Decimal("100")) for r in rubricas]
            ):
                if re.match(r"^\d{4}-\d{2}\b", rotulo) and not rotulo.startswith(("1082-", "1099-", "1138-", "1646-", "1170-", "1176-", "1181-", "1184-", "1191-", "1196-", "1200-")):
                    if val > Decimal("0.00"):
                        itens_estruturados.append({
                            "grupo": rotulo[:65],
                            "origem": "Extra DCTFWeb / Reinf",
                            "valor_folha": 0.0,
                            "valor_portal": float(val),
                            "diferenca": float(val),
                            "situacao": "Extra Reinf / Outros",
                        })
            if extras:
                partes.append("Códigos extras DCTF (Reinf/outros): " + ", ".join(extras))
            self._ultimo_cruzamento_itens = itens_estruturados
            return folha_bateu, (" | ".join(partes) if partes else "Totais por grupo conferidos no Visualizar.")
        except Exception as exc:
            logger.warning(f"Não foi possível detalhar Visualizar: {exc}")
            self._ultimo_cruzamento_itens = []
            return False, ""
        finally:
            try:
                pg.goto(sel.URL_DCTFWEB_LISTA, wait_until="domcontentloaded", timeout=25000)
            except Exception:
                pass

    def sair_com_seguranca(self) -> None:
        """Encerra a sessão no e-CAC via 'Sair com Segurança' para liberar o certificado compartilhado."""
        try:
            self._localizar_paginas()
            if self.ecac_page is not None:
                btn = self.ecac_page.locator(sel.BTN_SAIR_SEGURANCA)
                if btn.count() > 0:
                    btn.first.click()
                    time.sleep(1.0)
                    logger.info("Sessão e-CAC encerrada via 'Sair com Segurança'.")
        except Exception as exc:
            logger.warning(f"Não foi possível clicar em 'Sair com Segurança': {exc}")

    def processar_lote(
        self,
        empresas: List[Dict[str, Any]],
        competencia: str,
        apenas_conferir: bool = False,
        exigir_valor_esperado: bool = True,
        modo_prazo: str = "dia_15",
        baixar_recibo: bool = False,
        sair_ao_final: bool = False,
        evento_parar: Optional[threading.Event] = None,
        on_progresso: Optional[Callable[[int, int, Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Executa a conferência e/ou emissão de DARF Previdenciário (DCTFWeb) para um lote de empresas.
        """
        resultados: List[Dict[str, Any]] = []
        total = len(empresas)
        comp_pasta = competencia.replace("/", "-")
        comp_arquivo = competencia.replace("/", ".")

        processadas = 0
        for inicio in range(0, total, self.TAMANHO_LOTE_OUTORGANTES):
            if evento_parar and evento_parar.is_set():
                logger.warning("Processamento DCTFWeb interrompido pelo usuário.")
                break

            lote = empresas[inicio : inicio + self.TAMANHO_LOTE_OUTORGANTES]
            docs_lote = [limpar_documento(e.get("documento_limpo") or e.get("cnpj") or e.get("documento") or "") for e in lote]
            linhas = self._pesquisar_lote(docs_lote, competencia)

            divergentes_lote: List[tuple] = []
            for emp in lote:
                if evento_parar and evento_parar.is_set():
                    break

                doc_limpo = limpar_documento(emp.get("documento_limpo") or emp.get("cnpj") or emp.get("documento") or "")
                doc_fmt = formatar_documento(doc_limpo)
                razao = emp.get("razao_social") or doc_fmt
                esperado_raw = emp.get("valor_esperado")
                if esperado_raw is None:
                    esperado_raw = emp.get("total_geral")
                if esperado_raw is None:
                    esperado_raw = emp.get("fgts_esperado")
                valor_esperado = (
                    Decimal(str(esperado_raw)).quantize(Decimal("0.01"))
                    if esperado_raw is not None and float(esperado_raw) > 0
                    else None
                )

                # Localiza linha correspondente na tabela (prioriza Geral / Geral PF e Ativa)
                candidatas = [ln for ln in linhas if documentos_equivalentes(ln["ni"], doc_limpo)]
                candidatas_geral = [ln for ln in candidatas if "geral" in (ln.get("categoria") or "").lower()]
                escolhida = (candidatas_geral or candidatas or [None])[0]

                res: Dict[str, Any] = {
                    "cnpj": doc_fmt,
                    "razao_social": razao,
                    "competencia": competencia,
                    "valor_folha": float(valor_esperado) if valor_esperado is not None else 0.0,
                    "valor_portal": 0.0,
                    "situacao_dctf": "Não encontrada",
                    "data_transmissao": "",
                    "origem": "",
                    "tem_reinf": "Não",
                    "tem_maed": False,
                    "alerta_prazo": "",
                    "status": "FALHA",
                    "detalhes": "",
                    "guia_baixada": "",
                }

                if escolhida is None:
                    prazo_info = avaliar_situacao_prazo_e_maed(
                        competencia=competencia,
                        situacao="Não encontrada",
                        modo_prazo=modo_prazo,
                    )
                    res["alerta_prazo"] = prazo_info["alerta_texto"]
                    res["status"] = "NAO_ENCONTRADA"
                    res["detalhes"] = f"Nenhuma DCTFWeb encontrada para {competencia}."
                else:
                    sit = escolhida["situacao"]
                    saldo_portal = converter_decimal_br(escolhida["saldo_a_pagar"])
                    res["situacao_dctf"] = sit
                    res["data_transmissao"] = escolhida["data_transmissao"]
                    res["origem"] = escolhida["origem"]
                    res["tem_reinf"] = "Sim" if "reinf" in (escolhida["origem"] or "").lower() else "Não"
                    res["valor_portal"] = float(saldo_portal)

                    prazo_info = avaliar_situacao_prazo_e_maed(
                        competencia=competencia,
                        situacao=sit,
                        data_transmissao_str=escolhida["data_transmissao"],
                        texto_linha=escolhida["texto_linha"],
                        acoes_linha=escolhida["acoes"],
                        modo_prazo=modo_prazo,
                    )
                    res["tem_maed"] = prazo_info["tem_maed"]
                    res["alerta_prazo"] = prazo_info["alerta_texto"]

                    if sit.strip().lower() != "ativa":
                        res["status"] = "PENDENTE_TRANSMISSAO"
                        res["detalhes"] = f"DCTFWeb '{sit}' (não transmitida). {prazo_info['alerta_texto']}"
                    elif exigir_valor_esperado and valor_esperado is None:
                        res["status"] = "BLOQUEADO_SEM_VALOR"
                        res["detalhes"] = "Valor esperado da folha não informado (trava de segurança ativa)."
                    elif valor_esperado is not None and saldo_portal != valor_esperado:
                        diff = saldo_portal - valor_esperado
                        res["status"] = "DIVERGENCIA_VALOR"
                        res["detalhes"] = (
                            f"Divergência Folha (R$ {valor_esperado:.2f}) vs DCTFWeb (R$ {saldo_portal:.2f}) | "
                            f"Dif: R$ {diff:+.2f} | Origem: {escolhida['origem']}"
                        )
                        divergentes_lote.append((res, emp, escolhida, valor_esperado, saldo_portal, diff))
                    elif apenas_conferir:
                        res["status"] = "CONFERIDO_OK"
                        res["detalhes"] = f"Conferido no centavo (R$ {saldo_portal:.2f}). {prazo_info['alerta_texto']}"
                        logger.info(
                            f"[CONFERIDO_OK] {doc_fmt} ({razao}) -> R$ {saldo_portal:.2f} | "
                            f"Sit={sit} | {prazo_info['alerta_texto']}"
                        )
                    elif saldo_portal <= Decimal("0.00"):
                        res["status"] = "SEM_SALDO_A_PAGAR"
                        res["detalhes"] = f"Declaração Ativa com Saldo a Pagar R$ 0,00. {prazo_info['alerta_texto']}"
                    else:
                        pasta_emp = self.output_base_dir / comp_pasta / f"{doc_limpo}_{sanitizar_nome_arquivo(razao)}"
                        nome_darf = f"DARF INSS - {comp_arquivo}.pdf"
                        caminho_darf = None
                        if escolhida["chk_guia_id"]:
                            caminho_darf = self._baixar_darf_linha(
                                escolhida["chk_guia_id"],
                                pasta_emp,
                                nome_darf,
                                doc_limpo=doc_limpo,
                                competencia=competencia,
                            )
                        if baixar_recibo and escolhida["btn_recibo_id"]:
                            self._baixar_pdf_botao(escolhida["btn_recibo_id"], pasta_emp, f"Recibo DCTFWeb - {comp_arquivo}.pdf")

                        if caminho_darf:
                            res["guia_baixada"] = str(caminho_darf)
                            res["status"] = "SUCESSO"
                            res["detalhes"] = f"DARF emitido (R$ {saldo_portal:.2f}). {prazo_info['alerta_texto']}"
                        else:
                            res["status"] = "FALHA_DOWNLOAD"
                            res["detalhes"] = "Não foi possível baixar o DARF da linha."

                resultados.append(res)
                processadas += 1
                if on_progresso:
                    on_progresso(processadas, total, res)

            # Detalha as divergências ao fim do lote; se INSS + IRRF 0561-07 da folha baterem no centavo, libera DARF
            for res_div, emp_div, esc_div, v_esp, v_port, diff in divergentes_lote:
                if evento_parar and evento_parar.is_set():
                    break
                doc_div = limpar_documento(emp_div.get("documento_limpo") or emp_div.get("cnpj") or emp_div.get("documento") or "")
                folha_bateu = False
                cruzamento = ""
                self._ultimo_cruzamento_itens = []
                if esc_div.get("btn_visualizar_id"):
                    folha_bateu, cruzamento = self._cruzar_rubricas_visualizar(
                        esc_div["btn_visualizar_id"],
                        emp_div,
                        doc_limpo=doc_div,
                        competencia=competencia,
                    )
                res_div["cruzamento_detalhado"] = cruzamento
                res_div["cruzamento_itens"] = list(getattr(self, "_ultimo_cruzamento_itens", []))

                if folha_bateu:
                    doc_div = limpar_documento(emp_div.get("documento_limpo") or emp_div.get("cnpj") or emp_div.get("documento") or "")
                    razao_div = emp_div.get("razao_social") or res_div["cnpj"]
                    if not apenas_conferir and v_port > Decimal("0.00") and esc_div.get("chk_guia_id"):
                        pasta_emp = self.output_base_dir / comp_pasta / f"{doc_div}_{sanitizar_nome_arquivo(razao_div)}"
                        nome_darf = f"DARF INSS - {comp_arquivo}.pdf"
                        caminho_darf = self._baixar_darf_linha(
                            esc_div["chk_guia_id"],
                            pasta_emp,
                            nome_darf,
                            doc_limpo=doc_div,
                            competencia=competencia,
                        )
                        if baixar_recibo and esc_div.get("btn_recibo_id"):
                            self._baixar_pdf_botao(esc_div["btn_recibo_id"], pasta_emp, f"Recibo DCTFWeb - {comp_arquivo}.pdf")
                        if caminho_darf:
                            res_div["guia_baixada"] = str(caminho_darf)
                            res_div["status"] = "SUCESSO"
                            res_div["detalhes"] = (
                                f"DARF emitido (R$ {v_port:.2f} — INSS + IRRF Folha conferidos no centavo; "
                                f"{cruzamento}). {res_div['alerta_prazo']}"
                            )
                            logger.info(f"[SUCESSO_COM_REINF] {res_div['cnpj']} ({razao_div}) -> {res_div['detalhes']}")
                            continue
                    else:
                        res_div["status"] = "CONFERIDO_OK"
                        res_div["detalhes"] = f"INSS + IRRF Folha conferidos no centavo ({cruzamento}). {res_div['alerta_prazo']}"
                        logger.info(f"[CONFERIDO_COM_REINF] {res_div['cnpj']} ({razao_div}) -> {res_div['detalhes']}")
                        continue

                if cruzamento:
                    res_div["detalhes"] = f"{res_div['detalhes']} | Cruzamento: {cruzamento}"
                logger.warning(
                    f"[DIVERGENCIA] {res_div['cnpj']} ({res_div['razao_social']}) -> Folha=R$ {v_esp:.2f} "
                    f"[Seg={emp_div.get('inss_segurados', 0):.2f}, Pat={emp_div.get('inss_empresa_rat', 0):.2f}, "
                    f"Terc={emp_div.get('inss_terceiros', 0):.2f}, IRRF={emp_div.get('irrf_folha', 0):.2f}] "
                    f"vs DCTFWeb=R$ {v_port:.2f} ({esc_div['origem']}) | Dif={diff:+.2f}"
                    + (f" | {cruzamento}" if cruzamento else "")
                )

        if sair_ao_final:
            self.sair_com_seguranca()

        return resultados
