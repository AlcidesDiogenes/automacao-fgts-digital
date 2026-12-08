"""
Robô de Automação do Portal FGTS Digital.
Executa autenticação com Gov.br via A1, alternância de perfil por procuração,
emissão de guias GFD (com PIX) e download de relatórios de débitos.
"""

import os
import re
import random
import shutil
import hashlib
import tempfile
import glob
from pathlib import Path
from datetime import datetime, date
from decimal import Decimal, InvalidOperation
import time
import threading
from typing import Dict, Any, List, Optional, Callable, Tuple
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from src.modules.fgts_digital import selectors as sel
from src.modules.fgts_digital.parser import (
    limpar_cnpj,
    formatar_cnpj,
    sanitizar_nome_arquivo,
    converter_valor_br,
    formatar_nome_documento,
    extrair_valor_fgts_de_texto
)
from src.modules.fgts_digital.validacao_pdf import validar_pdf_documento
from src.utils.logger import logger
from config import settings


# Sobe do título do card até o quadro (sel.QUADRO_CARD_GUIA) e só o aceita com exatamente um título
# de card e um botão "Emitir". Marca o quadro com data-robo-card e devolve a marca ('' se recusado).
_JS_MARCAR_QUADRO = r"""(titulo, seletorQuadro) => {
  const reTitulo = /(Mensal|Rescis[óo]ria|Processo\s+Trabalhista|Consignado)\s*-\s*Vencimento/gi;
  let n = titulo.parentElement;
  while (n && n !== document.body) {
    if (n.matches(seletorQuadro)) {
      const emitir = [...n.querySelectorAll('button')].filter(b => /emitir/i.test(b.innerText || ''));
      const titulos = ((n.innerText || '').match(reTitulo) || []).length;
      if (emitir.length !== 1 || titulos !== 1) return '';
      if (!n.dataset.roboCard) n.dataset.roboCard = 'c' + Math.random().toString(36).slice(2);
      return n.dataset.roboCard;
    }
    n = n.parentElement;
  }
  return '';
}"""

# Acha, dentro do card, o título com texto exatamente igual à seção ("FGTS" / "Consignado") e o único
# botão de relatório PDF da mesma linha. Marca o botão com data-robo-pdf e devolve a marca ('' se ambíguo).
_JS_MARCAR_BOTAO_RELATORIO = r"""(card, secao) => {
  const alvo = secao.trim().toLowerCase();
  const ehPdf = b => /relat[óo]rio em pdf/i.test(b.getAttribute('aria-label') || '')
                     || !!b.querySelector('[class*="fa-file-pdf"]');
  const titulos = [...card.querySelectorAll('b, strong, span, legend, h1, h2, h3, h4, h5, h6')]
                    .filter(e => (e.innerText || '').trim().toLowerCase() === alvo);
  for (const t of titulos) {
    let n = t.parentElement;
    while (n && n !== card.parentElement) {
      const pdfs = [...n.querySelectorAll('button, a')].filter(ehPdf);
      if (pdfs.length === 1) {
        const b = pdfs[0];
        if (!b.dataset.roboPdf) b.dataset.roboPdf = 'p' + Math.random().toString(36).slice(2);
        return b.dataset.roboPdf;
      }
      if (pdfs.length > 1) break;
      n = n.parentElement;
    }
  }
  return '';
}"""


class FGTSDigitalBot:
    """Robô que navega pelo portal FGTS Digital executando a rotina de emissão em lote."""

    def __init__(self, page: Page, output_base_dir: Path):
        self.page = page
        self.output_base_dir = Path(output_base_dir)
        # Motivo da última reprovação de PDF (exibido nos detalhes do resultado)
        self.ultima_rejeicao: str = ""
        # True quando o portal pediu "Confirma nova emissão?" e o robô cancelou (ADR-0008)
        self.reemissao_bloqueada: bool = False
        # Controle de HTTP 429 (Too Many Requests) e cancelamento em lote
        self._rate_limit_detectado: bool = False
        self._rate_limit_retry_after: Optional[float] = None
        self._rate_limit_url: str = ""
        self._evento_parar: Optional[threading.Event] = None
        # Cache de respostas JSON das APIs internas do portal para a empresa atual
        self._cache_api_competencias: Optional[List[Dict[str, Any]]] = None
        self._cache_api_guia_v2: Dict[str, Dict[str, Any]] = {}
        self._registrar_listener_rede()

    def _limpar_cache_api_empresa(self) -> None:
        """Limpa o cache de respostas JSON ao trocar de empresa."""
        self._cache_api_competencias = None
        self._cache_api_guia_v2 = {}

    def _registrar_listener_rede(self) -> None:
        """Registra listener para detectar HTTP 429 e capturar JSONs internos do FGTS Digital."""
        try:
            if hasattr(self.page, "on"):
                self.page.on("response", self._ao_receber_resposta)
        except Exception:
            pass

    def _ao_receber_resposta(self, response: Any) -> None:
        """Callback de rede: sinaliza HTTP 429 e armazena respostas JSON úteis do portal."""
        try:
            status = getattr(response, "status", None)
            url = str(getattr(response, "url", "") or "")
            if status == 429:
                self._rate_limit_detectado = True
                self._rate_limit_url = url
                headers = getattr(response, "headers", None) or {}
                retry_after_raw = headers.get("retry-after") or headers.get("Retry-After")
                if retry_after_raw is not None:
                    try:
                        self._rate_limit_retry_after = max(1.0, float(str(retry_after_raw).strip()))
                    except (TypeError, ValueError):
                        pass
                logger.warning(f"HTTP 429 (Too Many Requests) detectado em: {self._rate_limit_url or 'FGTS Digital'}")
                return

            if status == 200 and "/cobranca/api/guia-rapida" in url and hasattr(response, "json"):
                if url.rstrip("/").endswith("/cobranca/api/guia-rapida"):
                    dados = response.json()
                    if isinstance(dados, list):
                        self._cache_api_competencias = dados
                else:
                    m = re.search(r"/cobranca/api/guia-rapida/v2/(\d{6})", url)
                    if m:
                        dados = response.json()
                        if isinstance(dados, dict):
                            self._cache_api_guia_v2[m.group(1)] = dados
        except Exception:
            pass

    def _limpar_estado_rate_limit(self) -> None:
        self._rate_limit_detectado = False
        self._rate_limit_retry_after = None
        self._rate_limit_url = ""

    def _esperar_com_cancelamento(self, segundos: float) -> bool:
        """Aguarda `segundos` permitindo interrupção imediata via `self._evento_parar`. Retorna False se cancelado."""
        if segundos <= 0:
            return not (self._evento_parar is not None and self._evento_parar.is_set())
        if self._evento_parar is not None:
            interrompido = self._evento_parar.wait(timeout=segundos)
            return not interrompido
        time.sleep(segundos)
        return True

    def _pagina_com_erro_429(self) -> bool:
        """Verifica se houve resposta HTTP 429 ou mensagem de 'Too Many Requests' exibida na página."""
        if self._rate_limit_detectado:
            return True
        try:
            titulo = (self.page.title() or "").lower()
            if "429" in titulo or "too many requests" in titulo:
                self._rate_limit_detectado = True
                return True
        except Exception:
            pass
        try:
            corpo = (self.page.inner_text("body") or "").lower()
            if (
                "429 too many requests" in corpo
                or "you have sent too many requests in a given amount of time" in corpo
            ):
                self._rate_limit_detectado = True
                return True
        except Exception:
            pass
        return False

    def _tratar_rate_limit_se_necessario(self, tentativa: int = 1, contexto: str = "") -> bool:
        """
        Se HTTP 429 foi detectado, aplica backoff exponencial (respeitando Retry-After quando disponível)
        e retorna True para indicar que a operação deve ser retentada. Retorna False se não houve 429.
        """
        if not self._pagina_com_erro_429():
            return False

        base = float(getattr(settings, "FGTS_RATE_LIMIT_BACKOFF_BASE", 30.0))
        espera_backoff = min(300.0, base * (2 ** max(0, tentativa - 1)))
        retry_after = self._rate_limit_retry_after or 0.0
        espera = max(espera_backoff, retry_after) + random.uniform(1.0, 5.0)
        max_tentativas = int(getattr(settings, "FGTS_RATE_LIMIT_MAX_TENTATIVAS", 3))

        sufixo = f" ({contexto})" if contexto else ""
        logger.warning(
            f"Rate limit HTTP 429 no FGTS Digital{sufixo}. "
            f"Aguardando {espera:.0f}s antes de retentar (tentativa {tentativa}/{max_tentativas})..."
        )
        self._limpar_estado_rate_limit()
        self._esperar_com_cancelamento(espera)
        return True

    def _intervalo_entre_empresas(self) -> float:
        """Retorna o intervalo (com jitter) entre empresas, lendo parâmetros ou configurações padrão."""
        params = settings.carregar_parametros()
        min_s = float(params.get("intervalo_entre_empresas_min", settings.FGTS_INTERVALO_EMPRESA_MIN))
        max_s = float(params.get("intervalo_entre_empresas_max", settings.FGTS_INTERVALO_EMPRESA_MAX))
        if max_s < min_s:
            max_s = min_s
        return random.uniform(max(0.0, min_s), max(0.0, max_s))

    def verificar_documento_baixado(
        self,
        caminho: Path,
        validacao: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str]:
        """
        Confere fisicamente se o documento foi salvo no disco, não está vazio e é um PDF válido.
        Quando `validacao` é informado, também valida CNPJ, competência, valor e tipo de relatório.
        """
        caminho = Path(caminho)
        if not caminho.exists() or not caminho.is_file():
            return False, f"Arquivo não encontrado no disco: {caminho.name}"
        try:
            tamanho = caminho.stat().st_size
        except OSError as e:
            return False, f"Erro ao acessar arquivo {caminho.name}: {e}"
        if tamanho <= 0:
            return False, f"Arquivo baixado está vazio (0 bytes): {caminho.name}"

        if validacao:
            return validar_pdf_documento(
                caminho,
                validacao["cnpj"],
                validacao["competencia"],
                valor_esperado=validacao.get("valor"),
                tipo_relatorio=validacao.get("tipo_relatorio"),
            )

        try:
            with open(caminho, "rb") as f:
                if not f.read(5).startswith(b"%PDF"):
                    return False, f"Arquivo salvo não possui cabeçalho PDF válido: {caminho.name}"
        except OSError as e:
            return False, f"Não foi possível ler {caminho.name}: {e}"
        return True, ""

    def _montar_caminhos_empresa(
        self,
        cnpj_limpo: str,
        razao_social: str,
        competencia: str,
        templates_nomes: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Monta a pasta da empresa e os caminhos dos documentos conforme o padrão configurado."""
        comp_pasta = competencia.replace("/", "-")
        razao_sanitizada = sanitizar_nome_arquivo(razao_social)[:40]
        pasta_empresa = self.output_base_dir / comp_pasta / f"{cnpj_limpo}_{razao_sanitizada}"

        tpls = {
            "guia": "FGTS - Competencia",
            "relatorio_fgts": "RE FGTS - Competencia",
            "relatorio_consignado": "Consignado FGTS - Competencia",
            **(templates_nomes or {}),
        }
        ctx = {"cnpj": cnpj_limpo, "razao_social": razao_social, "competencia": competencia}
        nome_guia = formatar_nome_documento(tpls.get("guia", "FGTS - Competencia"), ctx)
        nome_rel_fgts = formatar_nome_documento(tpls.get("relatorio_fgts", "RE FGTS - Competencia"), ctx)
        nome_rel_cons = formatar_nome_documento(tpls.get("relatorio_consignado", "Consignado FGTS - Competencia"), ctx)
        return {
            "pasta_empresa": pasta_empresa,
            "nome_guia": nome_guia,
            "nome_rel_fgts": nome_rel_fgts,
            "nome_rel_cons": nome_rel_cons,
            "caminho_guia": pasta_empresa / nome_guia,
            "caminho_rel_fgts": pasta_empresa / nome_rel_fgts,
            "caminho_rel_cons": pasta_empresa / nome_rel_cons,
        }

    def _verificar_guia_existente_na_pasta(
        self,
        caminho_guia: Path,
        cnpj_limpo: str,
        competencia: str,
        valor_referencia: float,
    ) -> Dict[str, Any]:
        """
        Verifica se já existe PDF de guia salvo na pasta da empresa.
        Retorna dict com `existe`, `mesmo_valor` e `motivo`.
        """
        caminho_guia = Path(caminho_guia)
        if not caminho_guia.exists() or not caminho_guia.is_file():
            return {"existe": False, "mesmo_valor": False, "motivo": ""}

        ok_base, motivo_base = self.verificar_documento_baixado(
            caminho_guia,
            validacao={"cnpj": cnpj_limpo, "competencia": competencia},
        )
        if not ok_base:
            return {"existe": True, "mesmo_valor": False, "motivo": motivo_base}

        if valor_referencia and valor_referencia > 0:
            ok_valor, motivo_valor = self.verificar_documento_baixado(
                caminho_guia,
                validacao={"cnpj": cnpj_limpo, "competencia": competencia, "valor": valor_referencia},
            )
            if ok_valor:
                return {"existe": True, "mesmo_valor": True, "motivo": ""}
            return {
                "existe": True,
                "mesmo_valor": False,
                "motivo": f"PDF existente na pasta possui valor diferente de R$ {valor_referencia:.2f} ({motivo_valor})",
            }

        return {"existe": True, "mesmo_valor": False, "motivo": "Sem valor de referência para comparar PDF existente"}

    def _arquivar_guia_anterior(self, caminho_guia: Path) -> Optional[Path]:
        """Move um PDF de guia anterior com valor divergente para a subpasta `_anteriores/`."""
        caminho_guia = Path(caminho_guia)
        if not caminho_guia.exists() or not caminho_guia.is_file():
            return None
        pasta_anteriores = caminho_guia.parent / "_anteriores"
        pasta_anteriores.mkdir(parents=True, exist_ok=True)
        carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")
        destino = pasta_anteriores / f"{caminho_guia.stem}_{carimbo}{caminho_guia.suffix}"
        shutil.move(str(caminho_guia), str(destino))
        logger.warning(f"Guia anterior com valor diferente movida para: {destino}")
        return destino

    @staticmethod
    def _para_decimal(valor: Any) -> Decimal:
        """Converte valores numéricos da API JSON para Decimal exato."""
        if valor is None or valor == "":
            return Decimal("0.00")
        try:
            return Decimal(str(valor))
        except (InvalidOperation, ValueError):
            return Decimal("0.00")

    @staticmethod
    def _competencia_para_aaaamm(competencia: str) -> str:
        """Converte 'MM/AAAA', 'AAAA-MM', 'AAAAMM' ou 'MMAAAA' para 'AAAAMM'."""
        txt = str(competencia or "").strip()
        m_br = re.match(r"^(\d{1,2})[/-](\d{4})$", txt)
        if m_br:
            return f"{m_br.group(2)}{int(m_br.group(1)):02d}"
        m_iso = re.match(r"^(\d{4})[/-](\d{1,2})$", txt)
        if m_iso:
            return f"{m_iso.group(1)}{int(m_iso.group(2)):02d}"
        dig = re.sub(r"\D", "", txt)
        if re.match(r"^(19|20)\d{2}(0[1-9]|1[0-3])$", dig):
            return dig
        if re.match(r"^(0[1-9]|1[0-3])(19|20)\d{2}$", dig):
            return f"{dig[2:]}{dig[:2]}"
        return ""

    @staticmethod
    def _aaaamm_para_competencia(aaaamm: str) -> str:
        """Converte 'AAAAMM' para 'MM/AAAA'."""
        s = re.sub(r"\D", "", str(aaaamm or ""))
        if len(s) != 6:
            return str(aaaamm or "")
        return f"{s[4:6]}/{s[:4]}"

    @staticmethod
    def _parse_data_iso(data_str: Any) -> Optional[date]:
        """Converte datas ISO ('2026-10-20' ou '2026-10-20T...') ou '20/10/2026' para date."""
        if not data_str:
            return None
        txt = str(data_str).strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(txt[:10], fmt).date()
            except ValueError:
                continue
        return None

    def _consultar_api_json(self, caminho_relativo: str) -> Optional[Any]:
        """
        Executa GET JSON dentro da sessão autenticada do navegador (`fetch` com credentials).
        Retorna o objeto desserializado ou None se indisponível.
        """
        if not hasattr(self.page, "evaluate"):
            return None
        url = (
            caminho_relativo
            if caminho_relativo.startswith("http")
            else f"https://fgtsdigital.sistema.gov.br{caminho_relativo}"
        )
        try:
            resp = self.page.evaluate(
                """async (targetUrl) => {
                    try {
                        const r = await fetch(targetUrl, { credentials: 'include' });
                        if (r.status === 429) return { __status: 429 };
                        if (!r.ok) return { __status: r.status };
                        return { __status: r.status, data: await r.json() };
                    } catch (e) {
                        return null;
                    }
                }""",
                url,
            )
            if not isinstance(resp, dict):
                return None
            if resp.get("__status") == 429:
                self._rate_limit_detectado = True
                self._rate_limit_url = url
                return None
            if resp.get("__status") == 200:
                return resp.get("data")
            return None
        except Exception:
            return None

    def _obter_competencias_abertas_api(self) -> List[Dict[str, Any]]:
        """Retorna a lista de competências em aberto da API `/cobranca/api/guia-rapida/`."""
        if self._cache_api_competencias is not None:
            return self._cache_api_competencias
        dados = self._consultar_api_json("/cobranca/api/guia-rapida/")
        if isinstance(dados, list):
            self._cache_api_competencias = dados
            return dados
        return []

    def _obter_detalhe_guia_v2_api(self, aaaamm: str) -> Optional[Dict[str, Any]]:
        """Retorna o JSON detalhado de `/cobranca/api/guia-rapida/v2/<AAAAMM>`."""
        if not aaaamm:
            return None
        if aaaamm in self._cache_api_guia_v2:
            return self._cache_api_guia_v2[aaaamm]
        dados = self._consultar_api_json(
            f"/cobranca/api/guia-rapida/v2/{aaaamm}"
            "?mensal=true&rescisorio=true&processoTrabalhista=true&consignado=true"
        )
        if isinstance(dados, dict):
            self._cache_api_guia_v2[aaaamm] = dados
            return dados
        return None

    def _extrair_valor_via_api(self, competencia: str) -> Optional[float]:
        """
        Tenta obter o valor exato da Guia Mensal via JSON interno (`/cobranca/api/guia-rapida/v2/<AAAAMM>`).
        Retorna float (ou None se a API não estiver disponível, permitindo fallback para leitura da tela).
        """
        aaaamm = self._competencia_para_aaaamm(competencia)
        dados = self._obter_detalhe_guia_v2_api(aaaamm)
        if not isinstance(dados, dict):
            return None
        agrupamentos = dados.get("agrupamentos") or []
        if not isinstance(agrupamentos, list) or not agrupamentos:
            return None
        # Prioriza agrupamento Mensal
        for ag in agrupamentos:
            tipo = str(ag.get("tipo", "")).lower()
            if "mensal" in tipo:
                val = self._para_decimal(ag.get("totalGuia") or (ag.get("totalizador") or {}).get("vlTotal"))
                if val > 0:
                    return float(val)
        return None

    def verificar_debitos_em_aberto_vencidos(
        self,
        competencia_referencia: str = "",
        hoje: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """
        Verifica via API interna do portal se há competências em aberto anteriores à atual
        ou com vencimento ultrapassado (ex.: FGTS do mês passado esquecido/vencido).
        Quando `competencia_referencia` está vazio, usa o mês/ano da data atual como referência
        e inclui até o mês atual caso seu vencimento já tenha passado.
        """
        hoje_ref = hoje or date.today()
        sem_mes_fixo = not bool(str(competencia_referencia or "").strip())
        aaaamm_ref = (
            f"{hoje_ref.year}{hoje_ref.month:02d}"
            if sem_mes_fixo
            else self._competencia_para_aaaamm(competencia_referencia)
        )
        competencias = self._obter_competencias_abertas_api()
        pendencias: List[Dict[str, Any]] = []

        if competencias:
            consultadas = 0
            for item in competencias:
                comp_raw = str(item.get("id") or item.get("competencia") or "").strip()
                aaaamm_item = self._competencia_para_aaaamm(comp_raw)
                if not aaaamm_item:
                    continue

                eh_anterior = bool(aaaamm_ref and aaaamm_item < aaaamm_ref)
                eh_mes_ref = bool(aaaamm_ref and aaaamm_item == aaaamm_ref)
                if not eh_anterior and not (sem_mes_fixo and eh_mes_ref):
                    continue

                if consultadas >= 12 or self._pagina_com_erro_429():
                    break
                consultadas += 1

                detalhe = self._obter_detalhe_guia_v2_api(aaaamm_item)
                comp_fmt = self._aaaamm_para_competencia(aaaamm_item)

                if isinstance(detalhe, dict) and isinstance(detalhe.get("agrupamentos"), list) and detalhe["agrupamentos"]:
                    for ag in detalhe["agrupamentos"]:
                        tot = ag.get("totalizador") or {}
                        valor_total = self._para_decimal(ag.get("totalGuia") or tot.get("vlTotal") or item.get("vlTotal"))
                        if valor_total <= 0:
                            continue
                        juros_multa = (
                            self._para_decimal(tot.get("vlJuros"))
                            + self._para_decimal(tot.get("vlMulta"))
                            + self._para_decimal(tot.get("vlEncargos"))
                        )
                        venc_str = str(ag.get("pagamentoAte") or "").strip()
                        dt_venc = self._parse_data_iso(venc_str)
                        vencido = bool((dt_venc and dt_venc < hoje_ref) or eh_anterior)
                        if sem_mes_fixo and eh_mes_ref and not vencido:
                            continue

                        guia_exist = ag.get("guiaExistente") or {}
                        num_guia = str(guia_exist.get("numero") or "").strip() if isinstance(guia_exist, dict) else ""
                        tem_guia = bool(num_guia or ag.get("temGuiasRelacionadas"))

                        if vencido:
                            situacao = "VENCIDO (Guia Aguardando Pagamento)" if tem_guia else "VENCIDO (Sem Guia Emitida)"
                        else:
                            situacao = "Em Aberto (Competência Anterior)"

                        pendencias.append({
                            "competencia": comp_fmt,
                            "tipo": str(ag.get("tipo") or "Mensal"),
                            "vencimento": dt_venc.strftime("%d/%m/%Y") if dt_venc else venc_str,
                            "valor_total": float(valor_total),
                            "juros_multa": float(juros_multa),
                            "situacao": situacao,
                            "guia_existente": num_guia,
                        })
                else:
                    if sem_mes_fixo and eh_mes_ref:
                        continue
                    valor_total = self._para_decimal(item.get("vlTotal"))
                    if valor_total > 0:
                        pendencias.append({
                            "competencia": comp_fmt,
                            "tipo": "FGTS",
                            "vencimento": "",
                            "valor_total": float(valor_total),
                            "juros_multa": 0.0,
                            "situacao": "VENCIDO (Sem Guia Emitida)" if eh_anterior else "Em Aberto",
                            "guia_existente": "",
                        })

        if not self._pagina_com_erro_429():
            if self._consultar_api_json("/cobranca/api/folha/verificar-notificacao-debito") is True:
                pendencias.append({
                    "competencia": "Notificação",
                    "tipo": "Notificação de Débito",
                    "vencimento": "",
                    "valor_total": 0.0,
                    "juros_multa": 0.0,
                    "situacao": "VENCIDO (Notificação com Pagamento Pendente)",
                    "guia_existente": "",
                })
            if self._consultar_api_json("/cobranca/api/folha/verificar-consignados-vencidos") is True:
                pendencias.append({
                    "competencia": "Consignado",
                    "tipo": "Consignado Vencido",
                    "vencimento": "",
                    "valor_total": 0.0,
                    "juros_multa": 0.0,
                    "situacao": "VENCIDO (Consignado em Atraso)",
                    "guia_existente": "",
                })

        return pendencias

    def _validar_ou_rejeitar(self, caminho: Path, validacao: Optional[Dict[str, Any]]) -> bool:
        """
        Confere existência física e conteúdo do PDF salvo. Se reprovado, move para '_rejeitados' dentro da pasta
        da empresa (nunca fica com o nome final) e registra o motivo.
        """
        ok, motivo = self.verificar_documento_baixado(caminho, validacao=validacao)
        if ok:
            return True
        if caminho.exists() and caminho.is_file():
            destino = caminho.parent / "_rejeitados" / caminho.name
            destino.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(caminho), str(destino))
            logger.error(f"PDF REPROVADO na validação ({motivo}). Arquivo movido para: {destino}")
        else:
            logger.error(f"PDF AUSENTE/INVÁLIDO na verificação ({motivo}).")
        self.ultima_rejeicao = f"{caminho.name}: {motivo}"
        return False

    # Observação: locator.is_visible(timeout=...) do Playwright IGNORA o timeout (não espera).
    # Os helpers abaixo fazem a espera de verdade, verificando todos os seletores a cada 250 ms
    # até o prazo. timeout_ms=0 significa "verificar só agora" (usado quando a página já foi
    # aguardada antes e a ausência do elemento é o caso normal, para não atrasar cada empresa).

    def _primeiro_visivel(self, seletores: List[str], timeout_ms: int) -> Optional[Any]:
        """Retorna o primeiro locator visível entre os seletores, aguardando até timeout_ms."""
        limite = time.time() + timeout_ms / 1000
        while True:
            for s in seletores:
                try:
                    el = self.page.locator(s).first
                    if el.is_visible():
                        return el
                except Exception:
                    continue
            if time.time() >= limite:
                return None
            time.sleep(0.25)

    def _clicar_primeiro_disponivel(self, seletores: List[str], timeout_ms: int = 5000) -> bool:
        """Clica no primeiro seletor que ficar visível em até timeout_ms."""
        el = self._primeiro_visivel(seletores, timeout_ms)
        if el is None:
            return False
        try:
            el.click()
            return True
        except Exception:
            return False

    def _elemento_visivel(self, seletores: List[str], timeout_ms: int = 3000) -> bool:
        """Verifica se algum dos seletores fica visível em até timeout_ms."""
        return self._primeiro_visivel(seletores, timeout_ms) is not None

    @staticmethod
    def _aguardar_visivel(locator: Any, timeout_ms: int) -> bool:
        """Aguarda um locator específico ficar visível (sem lançar exceção)."""
        try:
            locator.wait_for(state="visible", timeout=timeout_ms)
            return True
        except Exception:
            return False

    def _aguardar_carregamento_estabilizar(self, timeout_ms: int = 30000) -> None:
        """
        Aguarda o desaparecimento de spinners, overlays e telas de loading do portal Serpro/Gov.br,
        garantindo que o Angular e as requisições assíncronas tenham estabilizado.
        """
        limite = time.time() + (timeout_ms / 1000.0)
        time.sleep(0.3)
        while time.time() < limite:
            tem_loading = False
            for s in sel.INDICADORES_CARREGAMENTO:
                try:
                    el = self.page.locator(s).first
                    if el.is_visible():
                        tem_loading = True
                        break
                except Exception:
                    continue
            if not tem_loading:
                break
            time.sleep(0.3)

    def login(self) -> bool:
        """
        Navega para o portal do FGTS Digital e realiza login via Gov.br com Certificado Digital.
        Se já estiver conectado (ex: via CDP na janela ativa), reaproveita a sessão instantaneamente.
        """
        logger.info("Verificando sessão ativa no FGTS Digital...")
        try:
            # 1. Se já estiver no portal do FGTS Digital (ex: conexão CDP ou sessão persistente)
            if "fgtsdigital.sistema.gov.br" in self.page.url:
                self._clicar_primeiro_disponivel(sel.BTN_ACEITAR_COOKIES, timeout_ms=1000)
                if (
                    self._elemento_visivel(sel.MODAL_PERFIL_CONTAINER, timeout_ms=1000)
                    or self._elemento_visivel(sel.PERFIL_BTN_TROCAR, timeout_ms=1500)
                    or self._elemento_visivel(sel.CARD_GESTAO_GUIAS, timeout_ms=1500)
                ):
                    logger.info("Sessão autenticada ativa detectada no FGTS Digital!")
                    return True

            # 2. Navega até o portal caso não esteja
            self.page.goto(sel.URL_FGTS_PORTAL, wait_until="domcontentloaded")
            time.sleep(2.0)
            self._clicar_primeiro_disponivel(sel.BTN_ACEITAR_COOKIES, timeout_ms=1000)

            # Verifica se já está verdadeiramente logado
            if (
                self._elemento_visivel(sel.MODAL_PERFIL_CONTAINER, timeout_ms=2000)
                or self._elemento_visivel(sel.PERFIL_BTN_TROCAR, timeout_ms=2000)
                or self._elemento_visivel(sel.CARD_GESTAO_GUIAS, timeout_ms=2000)
            ):
                logger.info("Sessão ativa detectada no FGTS Digital.")
                return True

            # Localiza e clica no botão Entrar com gov.br
            logger.info("Localizando botão 'Entrar com gov.br'...")
            clicou_login = False
            for s_login in sel.LOGIN_BTN_GOV_BR:
                try:
                    btn = self.page.locator(s_login).first
                    if btn.is_visible():
                        btn.click()
                        clicou_login = True
                        logger.info(f"Clicou em 'Entrar com gov.br' via: {s_login}")
                        break
                except Exception:
                    continue

            if not clicou_login:
                try:
                    btn_text = self.page.get_by_text("gov.br", exact=False).first
                    if btn_text.is_visible():
                        btn_text.click()
                        clicou_login = True
                        logger.info("Clicou em 'Entrar com gov.br' via busca textual.")
                except Exception:
                    pass

            if not clicou_login:
                logger.error("Botão 'Entrar com gov.br' não foi localizado na página.")
                return False

            # Aguarda o redirecionamento e carregamento da tela de login do SSO Gov.br
            logger.info("Aguardando carregamento da tela de login do Gov.br...")
            try:
                self.page.wait_for_url("**/sso.acesso.gov.br/login**", timeout=25000)
            except Exception:
                logger.info("Verificando se já está na tela de login do Gov.br...")

            time.sleep(1.5)

            # Na página do SSO Gov.br, seleciona login com Certificado Digital
            logger.info("Localizando botão 'Seu certificado digital' no Gov.br...")
            self._elemento_visivel(sel.LOGIN_BTN_CERTIFICADO, timeout_ms=8000)
            clicou_cert = False
            for s_cert in sel.LOGIN_BTN_CERTIFICADO:
                try:
                    btn_c = self.page.locator(s_cert).first
                    if btn_c.is_visible():
                        btn_c.click()
                        clicou_cert = True
                        logger.info(f"Clicou em certificado via: {s_cert}")
                        break
                except Exception:
                    continue

            if not clicou_cert:
                try:
                    btn_cert_txt = self.page.get_by_text("certificado digital", exact=False).first
                    if btn_cert_txt.is_visible():
                        btn_cert_txt.click()
                        clicou_cert = True
                        logger.info("Clicou em certificado via busca textual.")
                except Exception as e:
                    logger.error(f"Não foi possível clicar em Certificado Digital no Gov.br: {e}")
                    return False

            # Monitora o retorno ao FGTS Digital ou telas intermediárias (ex: Captcha, Autorizar)
            logger.info("Autenticando mTLS do certificado e monitorando retorno ao FGTS Digital...")
            inicio_espera = time.time()
            tempo_limite = 90
            captcha_detectado = False
            retornou = False

            while time.time() - inicio_espera < tempo_limite:
                current_url = self.page.url

                # 1. Verifica se já retornou ao FGTS Digital
                if "fgtsdigital.sistema.gov.br" in current_url and "acessogov" not in current_url:
                    retornou = True
                    break

                # 2. Detecta desafio de segurança / Captcha do Gov.br
                tem_captcha = self._elemento_visivel(sel.CAPTCHA_DETECTORS, timeout_ms=500)
                if tem_captcha:
                    if not captcha_detectado:
                        captcha_detectado = True
                        tempo_limite = 240  # Concede até 4 minutos para intervenção humana no Captcha
                        logger.warning("[ATENÇÃO] Desafio de segurança (Captcha) detectado no Gov.br!")
                        logger.warning("Por favor, resolva o desafio na janela aberta do navegador...")
                    time.sleep(1.5)
                    continue

                # 3. Verifica se apareceu a tela de consentimento do Gov.br ("Autorizar")
                if not tem_captcha and self._elemento_visivel(sel.BTN_AUTORIZAR_GOV_BR, timeout_ms=800):
                    logger.info("Detectado botão 'Autorizar' no Gov.br. Clicando automaticamente...")
                    self._clicar_primeiro_disponivel(sel.BTN_AUTORIZAR_GOV_BR, timeout_ms=3000)
                    time.sleep(2.0)
                    continue

                time.sleep(1.0)

            if not retornou:
                pasta_log = settings.LOGS_DIR
                pasta_log.mkdir(parents=True, exist_ok=True)
                foto_erro = pasta_log / "erro_login_timeout.png"
                self.page.screenshot(path=str(foto_erro))
                logger.error(f"Tempo esgotado aguardando retorno do Gov.br. URL atual: {self.page.url}")
                return False

            self.page.wait_for_load_state("networkidle")
            time.sleep(2.0)

            if (
                self._elemento_visivel(sel.MODAL_PERFIL_CONTAINER, timeout_ms=8000)
                or self._elemento_visivel(sel.PERFIL_BTN_TROCAR, timeout_ms=8000)
                or self._elemento_visivel(sel.CARD_GESTAO_GUIAS, timeout_ms=5000)
                or "fgtsdigital.sistema.gov.br" in self.page.url
            ):
                logger.info("Login realizado com sucesso no FGTS Digital!")
                return True
            else:
                logger.error(f"Retorno do Gov.br não autenticou no FGTS Digital. URL final: {self.page.url}")
                return False

        except Exception as e:
            logger.error(f"Erro durante autenticação no FGTS Digital: {e}")
            return False

    def trocar_perfil(self, cnpj: str) -> Dict[str, Any]:
        """
        Altera o perfil ativo para o CNPJ do cliente outorgante via Procuração Eletrônica.
        """
        self._limpar_cache_api_empresa()
        cnpj_limpo = limpar_cnpj(cnpj)
        cnpj_fmt = formatar_cnpj(cnpj_limpo)
        logger.info(f"Alternando perfil para a empresa CNPJ: {cnpj_fmt}...")

        try:
            # 1. Se estiver em subpágina (ex: cobranca), retorna para a tela inicial de serviços
            if "servicos" not in self.page.url or "cobranca" in self.page.url:
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)

            # 2. Fecha eventuais avisos de cookies
            self._clicar_primeiro_disponivel(sel.BTN_ACEITAR_COOKIES, timeout_ms=0)

            # 3. Verifica se o modal já está visível; se não, clica em 'Trocar Perfil'
            modal_aberto = self._elemento_visivel(sel.MODAL_PERFIL_CONTAINER, timeout_ms=0)
            if not modal_aberto:
                logger.info("Abrindo modal de troca de perfil...")
                if not self._clicar_primeiro_disponivel(sel.PERFIL_BTN_TROCAR, timeout_ms=3000):
                    self._clicar_primeiro_disponivel(sel.PERFIL_MENU_USUARIO, timeout_ms=2000)
                    self._clicar_primeiro_disponivel(sel.PERFIL_BTN_TROCAR, timeout_ms=2000)
                time.sleep(1.0)

            # 4. Seleciona a opção 'Procurador' no dropdown de Perfil (se não estiver selecionada)
            val_perfil = self.page.locator("ng-select .ng-value-label").all_text_contents()
            if not any("Procurador" in str(v) for v in val_perfil):
                logger.info("Selecionando opção 'Procurador' no dropdown...")
                self._clicar_primeiro_disponivel(sel.PERFIL_DROPDOWN_CONTAINER, timeout_ms=2000)
                time.sleep(0.4)
                self._clicar_primeiro_disponivel(sel.PERFIL_OPCAO_PROCURADOR, timeout_ms=2500)
                time.sleep(0.5)

            # 5. Preenche o CNPJ outorgante
            input_preenchido = False
            for s in sel.PERFIL_INPUT_CNPJ_OUTORGANTE:
                try:
                    campo = self.page.locator(s).first
                    if campo.is_visible():
                        campo.fill("")
                        campo.fill(cnpj_limpo)
                        input_preenchido = True
                        logger.info(f"CNPJ {cnpj_fmt} preenchido.")
                        break
                except Exception:
                    continue

            if not input_preenchido:
                msg = f"Campo de inserção do CNPJ outorgante não localizado para {cnpj_fmt}."
                logger.warning(msg)
                return {"sucesso": False, "motivo": msg}

            time.sleep(0.4)

            # 6. Clica em confirmar troca ('Selecionar' ou 'Definir')
            logger.info("Confirmando seleção de perfil...")
            if not self._clicar_primeiro_disponivel(sel.PERFIL_BTN_CONFIRMAR_TROCA, timeout_ms=3000):
                msg = "Botão de confirmação da troca de perfil não localizado"
                logger.warning(f"{cnpj_fmt}: {msg}")
                return {"sucesso": False, "status": "Perfil não confirmado", "motivo": msg}
            time.sleep(2.5)

            # 7. Verifica se houve erro de procuração ou bloqueio retornado no modal
            if self._elemento_visivel(sel.ALERTA_PROCURACAO_INVALIDA, timeout_ms=0):
                msg = "Sem procuração ativa ou permissão no FGTS Digital"
                logger.warning(f"{cnpj_fmt}: {msg}")
                try:
                    self.page.locator("button:has-text('Cancelar')").first.click()
                except Exception:
                    pass
                return {"sucesso": False, "motivo": msg}

            mensagens_erro = self.page.locator(".modal-body .invalid-feedback, .modal-body br-alert-messages .message").all_text_contents()
            erros_relevantes = [m.strip() for m in mensagens_erro if m.strip() and "obrigatório" not in m.lower()]
            if erros_relevantes:
                msg = " | ".join(erros_relevantes)
                logger.warning(f"{cnpj_fmt}: Erro no portal: {msg}")
                try:
                    self.page.locator("button:has-text('Cancelar')").first.click()
                except Exception:
                    pass
                return {"sucesso": False, "motivo": msg}

            # 8. Só segue se a barra de perfil mostrar o CNPJ escolhido (evita emitir no perfil anterior)
            if not self._confirmar_perfil_ativo(cnpj_limpo):
                msg = "A barra de perfil não exibe o CNPJ selecionado após a troca"
                logger.warning(f"{cnpj_fmt}: {msg}. Empresa ignorada por segurança.")
                return {"sucesso": False, "status": "Perfil não confirmado", "motivo": msg}

            logger.info(f"Perfil alterado com sucesso para {cnpj_fmt}.")
            return {"sucesso": True}

        except Exception as e:
            logger.error(f"Erro ao trocar perfil para {cnpj_fmt}: {e}")
            return {"sucesso": False, "motivo": str(e)}

    def _textos_indicador_perfil(self) -> List[str]:
        """
        Textos dos elementos que exibem o perfil ativo. Usa os seletores dedicados (ex.: span.dados-perfil);
        só recorre à vizinhança do botão 'Trocar Perfil' se nenhum deles existir na tela.
        """
        textos = []
        for s in sel.PERFIL_INDICADOR_ATIVO:
            try:
                for el in self.page.locator(s).all():
                    if el.is_visible():
                        textos.append(el.inner_text())
            except Exception:
                continue
        if textos:
            return textos
        for s in sel.PERFIL_BTN_TROCAR:
            try:
                btn = self.page.locator(s).first
                if btn.count() > 0 and btn.is_visible():
                    for nivel in (1, 2, 3):
                        textos.append(btn.locator(f"xpath=ancestor::*[{nivel}]").first.inner_text())
                    break
            except Exception:
                continue
        return textos

    def _confirmar_perfil_ativo(self, cnpj_limpo: str, timeout_s: float = 8.0) -> bool:
        """
        Aguarda o modal de perfil fechar e a barra de perfil exibir o CNPJ (ou a raiz) escolhido.
        O FGTS Digital identifica o empregador pela raiz do CNPJ, por isso a raiz é suficiente.
        """
        import re
        raiz = cnpj_limpo[:8]
        padrao = re.compile(rf"(?<![\d.]){raiz[:2]}\.?{raiz[2:5]}\.?{raiz[5:]}")
        limite = time.time() + timeout_s
        while time.time() < limite:
            modal_aberto = self._elemento_visivel(sel.MODAL_PERFIL_CONTAINER, timeout_ms=0)
            if not modal_aberto and any(padrao.search(t or "") for t in self._textos_indicador_perfil()):
                return True
            time.sleep(0.5)
        return False

    def _obter_container_mensal(self, fgts_esperado: float = 0.0) -> Optional[Any]:
        """
        Localiza o QUADRO do card Mensal na tela de Guia Rápida.

        No portal real (conferido em 12/11/2026) cada agrupamento é um `div.border-solid-sm` com o
        título "<b>Mensal</b> - Vencimento da Guia", o botão "Emitir guia", as guias relacionadas e as
        linhas de relatório FGTS/Consignado. O quadro é o ancestral mais próximo do título que casa com
        `sel.QUADRO_CARD_GUIA`, e só é aceito se tiver exatamente UM título de card e UM botão "Emitir".
        Antes, blocos maiores eram aceitos e o "card" chegava a ser a página inteira: o relatório
        Consignado saía do botão do FGTS e Emitir/Reimprimir podiam ser de outro card.

        Com mais de um card Mensal, escolhe o de valor mais próximo de `fgts_esperado`
        (ou o de maior valor quando `fgts_esperado` é 0).
        """
        try:
            titulos = self.page.get_by_text(re.compile(r"Mensal\s*-\s*Vencimento", re.IGNORECASE)).all()
        except Exception as e:
            logger.debug(f"Aviso ao procurar o título do card Mensal: {e}")
            return None

        candidatos = []
        marcas_vistas = set()
        for titulo in titulos:
            try:
                if not titulo.is_visible():
                    continue
                marca = titulo.evaluate(_JS_MARCAR_QUADRO, ", ".join(sel.QUADRO_CARD_GUIA))
                if not marca or marca in marcas_vistas:
                    continue
                marcas_vistas.add(marca)
                quadro = self.page.locator(f"[data-robo-card='{marca}']").first
                txt = quadro.inner_text()
                val = extrair_valor_fgts_de_texto(txt, fgts_esperado=fgts_esperado)
                candidatos.append((quadro, val, txt))
            except Exception as e:
                logger.debug(f"Aviso ao avaliar um card Mensal: {e}")

        if not candidatos:
            return None

        if len(candidatos) == 1:
            cand, val, _ = candidatos[0]
            logger.info(f"Card da Guia Mensal identificado (Valor apurado: R$ {val:.2f}).")
            return cand

        logger.info(f"Foram identificados {len(candidatos)} cards mensais na tela. Selecionando o mais adequado...")
        for idx, (_, val, _) in enumerate(candidatos, 1):
            logger.info(f"  -> Card {idx}: Valor apurado R$ {val:.2f}")

        if fgts_esperado > 0:
            candidatos.sort(key=lambda item: abs(item[1] - fgts_esperado))
            melhor_cand, melhor_val, _ = candidatos[0]
            logger.info(
                f"Card selecionado por proximidade com valor esperado: R$ {melhor_val:.2f} (Esperado: R$ {fgts_esperado:.2f} | Dif: R$ {abs(melhor_val - fgts_esperado):.2f})."
            )
            return melhor_cand
        candidatos.sort(key=lambda item: item[1], reverse=True)
        melhor_cand, melhor_val, _ = candidatos[0]
        logger.info(f"Card selecionado pelo maior valor apurado: R$ {melhor_val:.2f}.")
        return melhor_cand

    def _extrair_valor_tela_fgts(self, container_mensal: Optional[Any] = None, fgts_esperado: float = 0.0) -> float:
        """
        Extrai o valor numérico total a recolher da Guia Rápida MENSAL.
        Prioriza o container e bloco exclusivo da guia Mensal para evitar que guias rescisórias
        não pagas pelo cliente (ou outros débitos) somados no 'Total Devedor' causem falsas divergências.
        """
        import re

        # 1. Se temos o container isolado do card Mensal, avalia o texto exclusivo dele
        if container_mensal:
            try:
                txt_mensal = container_mensal.inner_text()
                val = extrair_valor_fgts_de_texto(txt_mensal, fgts_esperado=fgts_esperado)
                if val > 0:
                    logger.info(f"Valor extraído diretamente do card Mensal: R$ {val:.2f}")
                    return val
            except Exception as e:
                logger.warning(f"Erro ao extrair valor do container mensal: {e}")

        # 2. Avalia o texto da página inteira usando o parser especializado em Mensal
        try:
            texto_geral = self.page.inner_text("body")
            val = extrair_valor_fgts_de_texto(texto_geral, fgts_esperado=fgts_esperado)
            if val > 0:
                logger.info(f"Valor Mensal identificado via parser textual: R$ {val:.2f}")
                return val
        except Exception as e:
            logger.debug(f"Erro ao ler texto geral da página: {e}")

        # 3. Busca por seletores específicos mapeados
        for seletor in sel.CAMPOS_VALOR_TOTAL_TELA:
            try:
                elementos = self.page.locator(seletor).all()
                for el in elementos:
                    texto = el.inner_text().strip()
                    val = converter_valor_br(texto)
                    if val > 0:
                        return val
            except Exception:
                continue

        return 0.0

    def _selecionar_competencia_e_pesquisar(self, competencia: str, timeout_ms: int = 35000) -> bool:
        """
        Na tela de Emissão de Guia Rápida, seleciona a competência no dropdown <ng-select>
        e clica no botão 'Pesquisar'.
        """
        logger.info(f"Configurando competência '{competencia}' e executando pesquisa...")
        try:
            # Aguarda eventual spinner/carregamento inicial antes de procurar os componentes
            self._aguardar_carregamento_estabilizar(timeout_ms=10000)

            # Aguarda o formulário de filtros OU o aviso de 'sem débitos'. Sem débito em aberto
            # (COB0003), o portal não exibe o filtro de competência (confirmado em 27/10/2026).
            self.page.wait_for_selector(
                "ng-select, button:has-text('Pesquisar'), " + ", ".join(sel.ALERTA_SEM_DEBITOS),
                timeout=timeout_ms
            )
            if self._elemento_visivel(sel.ALERTA_SEM_DEBITOS, timeout_ms=0) and not self.page.locator("ng-select").first.is_visible():
                logger.info("Portal informa que não há débitos em aberto (COB0003); filtro de competência não exibido.")
                return True

            ng_select = self.page.locator("ng-select").first
            if not ng_select.is_visible():
                logger.warning("Campo ng-select de competência não visível.")
                return False

            texto_atual = ng_select.inner_text().strip()
            logger.info(f"Competência atualmente exibida no campo: '{texto_atual}'")
            
            # Se a competência desejada não estiver selecionada, altera
            if competencia not in texto_atual:
                logger.info(f"Alterando competência para '{competencia}'...")
                
                # Clica no botão de limpar se estiver visível
                btn_clear = ng_select.locator(".ng-clear-wrapper, span.ng-clear")
                if btn_clear.count() > 0 and btn_clear.first.is_visible():
                    btn_clear.first.click()
                    time.sleep(0.3)

                # Abre o dropdown
                ng_select.click()
                time.sleep(0.4)

                # Preenche o input do ng-select
                input_text = ng_select.locator("input[type='text'], input[role='combobox']")
                if input_text.count() > 0:
                    input_text.first.fill(competencia)
                    time.sleep(0.5)

                # Clica na opção correspondente na lista suspensa
                opcao = self.page.locator(f".ng-dropdown-panel .ng-option:has-text('{competencia}')").first
                if self._aguardar_visivel(opcao, 3000):
                    opcao.click()
                    logger.info(f"Opção '{competencia}' clicada no dropdown.")
                else:
                    self.page.keyboard.press("Enter")
                    logger.info(f"Pressionado Enter para selecionar '{competencia}'.")

                time.sleep(0.5)

            # Clica no botão Pesquisar
            logger.info("Clicando no botão 'Pesquisar'...")
            btn_pesquisar = self.page.locator("button.secondary:has-text('Pesquisar'), button:has-text('Pesquisar')").first
            if btn_pesquisar.is_visible():
                btn_pesquisar.click()
            else:
                self._clicar_primeiro_disponivel(sel.GUIA_RAPIDA_BTN_PESQUISAR, timeout_ms=3000)

            # Aguarda a resposta da pesquisa (débitos carregados ou alerta sem débitos)
            self._aguardar_carregamento_estabilizar(timeout_ms=25000)
            try:
                self.page.wait_for_selector(
                    "button:has-text('Emitir guia'), div:has-text('Total Devedor'), div:has-text('COB0003'), div:has-text('Não há débitos'), .alerta-sem-debitos",
                    timeout=25000
                )
            except Exception:
                logger.warning("Tempo limite ao aguardar resultado da pesquisa de débitos.")

            return True

        except Exception as e:
            logger.error(f"Erro ao selecionar competência e pesquisar: {e}")
            return False

    def _baixar_relatorio_pdf(
        self,
        secao_nome: str,
        caminho_destino: Path,
        container_mensal: Optional[Any] = None,
        validacao: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Baixa o relatório PDF da linha `secao_nome` ('FGTS' ou 'Consignado') do card Mensal.

        No portal real (12/11/2026) cada linha tem o título <b>FGTS</b> ou <b>Consignado</b>
        (span.titleConsignado) e, ao lado, o próprio botão "Imprimir relatório em PDF". Só é clicado
        o botão da MESMA linha do título. Sem card ou sem a linha, não baixa: não há mais o recurso de
        "n-ésimo botão PDF da página", que salvava o relatório FGTS com o nome de Consignado.
        O conteúdo é conferido pelo tipo (o de Consignado tem "Trabalhadores Consignado").
        """
        logger.info(f"Buscando o botão do relatório PDF ({secao_nome}) no card Mensal...")
        if container_mensal is None:
            logger.warning(f"Card Mensal não identificado: relatório {secao_nome} não baixado.")
            return False
        caminho_destino.parent.mkdir(parents=True, exist_ok=True)

        try:
            marca = container_mensal.evaluate(_JS_MARCAR_BOTAO_RELATORIO, secao_nome)
        except Exception as e:
            logger.warning(f"Falha ao procurar a linha '{secao_nome}' no card Mensal: {e}")
            return False
        if not marca:
            logger.warning(f"Linha '{secao_nome}' com botão de relatório PDF não encontrada no card Mensal.")
            return False
        btn_alvo = container_mensal.locator(f"[data-robo-pdf='{marca}']").first

        if validacao:
            validacao = {**validacao, "tipo_relatorio": secao_nome.lower()}
        try:
            with self.page.expect_download(timeout=15000) as download_info:
                btn_alvo.click()
            download = download_info.value
            download.save_as(str(caminho_destino))
            if not self._validar_ou_rejeitar(caminho_destino, validacao):
                return False
            logger.info(f"Relatório PDF ({secao_nome}) baixado com sucesso: {caminho_destino.name}")
            return True
        except Exception as e:
            logger.warning(f"Erro ou tempo limite ao baixar relatório PDF ({secao_nome}): {e}")
            return False

    def _guias_relacionadas(self, container_mensal: Optional[Any]) -> List[Any]:
        """
        Links 'Reimprimir guia' do bloco 'Guias relacionadas aguardando pagamento' do card Mensal.
        Lista vazia quando a competência ainda não tem guia emitida (ADR-0008).
        """
        if container_mensal is None:
            return []
        links = []
        for s in sel.LINK_REIMPRIMIR_GUIA:
            try:
                for el in container_mensal.locator(s).all():
                    if el.is_visible():
                        links.append(el)
            except Exception:
                continue
            if links:
                break
        return links

    def _reimprimir_guia(self, link: Any, caminho_guia: Path, validacao: Dict[str, Any]) -> bool:
        """
        Baixa a guia já emitida pelo link 'Reimprimir guia' (não gera guia nova) e valida CNPJ,
        competência e valor. Reprovada, vai para '_rejeitados' e nunca fica com o nome final.
        """
        caminho_guia.parent.mkdir(parents=True, exist_ok=True)
        # Relatórios já salvos não podem ser aceitos como guia; a própria guia antiga pode ser sobrescrita.
        hashes_existentes = {
            self._hash_arquivo(p) for p in caminho_guia.parent.glob("*.pdf") if p.resolve() != caminho_guia.resolve()
        }
        try:
            with self.page.expect_download(timeout=30000) as info:
                link.click()
            info.value.save_as(str(caminho_guia))
        except Exception as e:
            logger.warning(f"Reimpressão da guia não gerou download: {e}")
            return False
        return self._aceitar_guia_salva(caminho_guia, hashes_existentes, validacao)

    def _modal_nova_emissao(self, timeout_ms: int) -> Optional[Any]:
        """
        Retorna o modal 'Gerar guia - Confirma nova emissão?' se ele abrir até timeout_ms.
        Nos logs reais (11 e 12/11/2026) o portal só mostra confirmação ao reemitir, então
        qualquer modal com 'Confirmar' depois de 'Emitir guia' é tratado como reemissão.
        Botões 'Confirmar' fora de modal são ignorados.
        """
        limite = time.time() + timeout_ms / 1000
        while True:
            for s in sel.MODAL_CONFIRMACAO_EMISSAO:
                try:
                    for el in self.page.locator(s).all():
                        if el.is_visible():
                            texto = el.inner_text()
                            if re.search(r"nova\s+emiss", texto, re.IGNORECASE) or "Confirmar" in texto:
                                return el
                except Exception:
                    continue
            if time.time() >= limite:
                return None
            time.sleep(0.25)

    def _cancelar_modal(self, modal: Any) -> None:
        """Fecha o modal de reemissão pelo botão Cancelar (nunca confirma)."""
        for s in ["button:has-text('Cancelar')", "button:has-text('Não')", "button:has-text('Fechar')", "button[aria-label*='Fechar' i]"]:
            try:
                btn = modal.locator(s).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click()
                    time.sleep(0.5)
                    return
            except Exception:
                continue
        logger.warning("Botão Cancelar do modal de reemissão não encontrado; o modal será descartado ao sair da tela.")

    @staticmethod
    def _hash_arquivo(caminho: Path) -> str:
        with open(caminho, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()

    def _recuperar_pdf_temp_recente(self, desde: float, ignorar_hashes: set) -> Optional[Path]:
        """
        Recupera o PDF gerado no diretório temporário do Playwright/Chrome DEPOIS do clique em 'Emitir'.
        Usado quando o evento CDP do download não é disparado. Ignora arquivos já salvos para a empresa
        (ex.: relatórios analíticos) e o resultado ainda passa pela validação de conteúdo.
        """
        temp_dir = tempfile.gettempdir()
        padrao = os.path.join(temp_dir, "playwright-artifacts-*", "*")
        arquivos = glob.glob(padrao)
        candidatos = []
        for arq in arquivos:
            try:
                mtime = os.path.getmtime(arq)
                if mtime < desde:
                    continue
                with open(arq, "rb") as f:
                    magic = f.read(5)
                if magic.startswith(b"%PDF") and self._hash_arquivo(Path(arq)) not in ignorar_hashes:
                    candidatos.append((mtime, Path(arq)))
            except Exception:
                continue
        if candidatos:
            candidatos.sort(key=lambda x: x[0], reverse=True)
            return candidatos[0][1]
        return None

    def _aceitar_guia_salva(self, caminho_guia: Path, hashes_existentes: set, validacao: Optional[Dict[str, Any]]) -> bool:
        """Rejeita a guia se for cópia de um PDF já salvo para a empresa ou se o conteúdo não conferir."""
        if self._hash_arquivo(caminho_guia) in hashes_existentes:
            destino = caminho_guia.parent / "_rejeitados" / caminho_guia.name
            destino.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(caminho_guia), str(destino))
            self.ultima_rejeicao = f"{caminho_guia.name}: arquivo idêntico a um relatório já salvo"
            logger.error(f"PDF REPROVADO: a 'guia' baixada é cópia de um relatório já salvo. Movido para: {destino}")
            return False
        if not self._validar_ou_rejeitar(caminho_guia, validacao):
            return False
        logger.info(f"Guia GFD salva e validada com sucesso: {caminho_guia.name}")
        return True

    def _emitir_guia_gfd(
        self,
        caminho_guia: Path,
        container_mensal: Optional[Any] = None,
        validacao: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Clica no botão 'Emitir guia' DENTRO do card Mensal selecionado e intercepta o download da GFD.
        Se o portal pedir 'Confirma nova emissão?', CANCELA e marca `reemissao_bloqueada` (ADR-0008).
        Sem card Mensal identificado, não emite. Todo PDF salvo passa pela validação de conteúdo.
        """
        logger.info("Solicitando emissão da guia GFD Mensal...")
        caminho_guia.parent.mkdir(parents=True, exist_ok=True)

        if container_mensal is None:
            logger.warning("Card da Guia Mensal não identificado: emissão bloqueada por segurança.")
            return False

        # PDFs já salvos para a empresa (ex.: relatórios) não podem ser aceitos como guia
        hashes_existentes = {self._hash_arquivo(p) for p in caminho_guia.parent.glob("*.pdf")}
        inicio_emissao = time.time()

        downloads_capturados = []

        def on_download(download):
            logger.info(f"Evento de download capturado pelo Playwright: {download.suggested_filename}")
            downloads_capturados.append(download)

        try:
            self.page.on("download", on_download)
        except Exception:
            pass

        try:
            # 1. Localiza o botão 'Emitir guia' somente dentro do card Mensal selecionado
            #    (botões fora do card podem pertencer a guias Rescisórias ou residuais).
            #    Nenhum 'Confirmar' é clicado: confirmação só aparece em reemissão (ADR-0008).
            btn_emitir = None
            try:
                for s_btn in ["button:has-text('Emitir guia')", "button:has-text('Emitir Guia')", "button:has-text('Emitir')"]:
                    loc = container_mensal.locator(s_btn)
                    if loc.count() > 0 and loc.first.is_visible():
                        btn_emitir = loc.first
                        logger.info("Botão 'Emitir guia' localizado diretamente no card Mensal.")
                        break
            except Exception:
                pass

            if not btn_emitir:
                logger.warning("Botão 'Emitir guia' não localizado dentro do card Mensal.")
                return False

            logger.info("Clicando no botão 'Emitir guia' da Guia Mensal...")
            btn_emitir.click()
            time.sleep(1.0)

            # 2. Modal 'Confirma nova emissão?' = já existe guia: cancela e não emite
            modal = self._modal_nova_emissao(timeout_ms=3000)
            if modal is not None:
                logger.warning("Portal pediu 'Confirma nova emissão?': a competência já tem guia. Reemissão CANCELADA.")
                self._cancelar_modal(modal)
                self.reemissao_bloqueada = True
                return False

            # 3. Aguarda até 15 segundos para o download ser despachado
            for _ in range(30):
                if downloads_capturados:
                    break
                time.sleep(0.5)

            # 4. Se ainda não capturou, tenta botões pós-emissão (Baixar Guia, etc.)
            if not downloads_capturados:
                seletores_pos = [
                    "button:has-text('Baixar Guia')",
                    "button:has-text('Baixar guia')",
                    "button:has-text('Download')",
                    "button:has-text('Baixar')",
                    "a:has-text('Baixar Guia')",
                    "a:has-text('Baixar')",
                    "button:has-text('Imprimir Guia')"
                ]
                for s_pos in seletores_pos:
                    btn_pos = self.page.locator(s_pos).first
                    if btn_pos.is_visible():
                        logger.info(f"Clicando no botão de download '{s_pos}'...")
                        btn_pos.click()
                        time.sleep(2.0)
                        break

            # Aguarda mais alguns segundos para finalização
            for _ in range(10):
                if downloads_capturados:
                    break
                time.sleep(0.5)

            # 5. Salva o arquivo baixado via evento do Playwright
            if downloads_capturados:
                download_obj = downloads_capturados[-1]
                download_obj.save_as(str(caminho_guia))
                return self._aceitar_guia_salva(caminho_guia, hashes_existentes, validacao)

            # 6. Fallback: PDF criado na pasta temporária do Playwright DEPOIS do clique em 'Emitir'
            logger.info("Verificando se o arquivo da guia foi salvo em diretório temporário...")
            pdf_temp = self._recuperar_pdf_temp_recente(desde=inicio_emissao, ignorar_hashes=hashes_existentes)
            if pdf_temp and pdf_temp.exists():
                shutil.copy(str(pdf_temp), str(caminho_guia))
                logger.info(f"Guia GFD recuperada via pasta temporária ({pdf_temp.stat().st_size} bytes). Validando conteúdo...")
                return self._aceitar_guia_salva(caminho_guia, hashes_existentes, validacao)

            logger.warning("Nenhum download de guia GFD foi concluído ou localizado.")
            return False

        except Exception as e:
            logger.error(f"Erro ao processar emissão da guia GFD: {e}")
            return False
        finally:
            try:
                self.page.remove_listener("download", on_download)
            except Exception:
                pass

    def _anexar_pendencias_vencidas(self, resultado: Dict[str, Any], competencia: str, cnpj_fmt: str) -> None:
        """Consulta competências em aberto/vencidas via API interna e anexa ao resultado da empresa."""
        try:
            pendencias = self.verificar_debitos_em_aberto_vencidos(competencia)
        except Exception as e:
            logger.warning(f"{cnpj_fmt}: Falha ao verificar débitos em aberto/vencidos: {e}")
            return
        resultado["pendencias_vencidas"] = pendencias
        resultado["qtd_vencidos"] = len(pendencias)
        if not pendencias:
            resultado["resumo_vencidos"] = ""
            return
        partes = [
            f"{p['competencia']} ({p['tipo']}, R$ {p['valor_total']:.2f} - {p['situacao']})"
            for p in pendencias
        ]
        resumo = "; ".join(partes)
        resultado["resumo_vencidos"] = resumo
        logger.warning(f"{cnpj_fmt}: ATENÇÃO! {len(pendencias)} débito(s) em aberto/vencido(s): {resumo}")
        det_atual = (resultado.get("detalhes") or "").strip()
        aviso = f"⚠ EM ABERTO/VENCIDO: {resumo}"
        resultado["detalhes"] = f"{det_atual} | {aviso}" if det_atual else aviso

    def verificar_apenas_vencidos_empresa(self, cnpj: str, razao_social: str) -> Dict[str, Any]:
        """
        Consulta apenas se a empresa possui FGTS em aberto/vencido sem depender de competência informada.
        """
        cnpj_limpo = limpar_cnpj(cnpj)
        cnpj_fmt = formatar_cnpj(cnpj_limpo)
        resultado = {
            "cnpj": cnpj_limpo,
            "cnpj_formatado": cnpj_fmt,
            "razao_social": razao_social,
            "competencia": "VENCIDOS",
            "status": "Sem Débitos Vencidos / Em Aberto",
            "valor_guia": 0.0,
            "fgts_esperado": 0.0,
            "diferenca": 0.0,
            "arquivo_guia": "",
            "arquivo_relatorio": "",
            "pendencias_vencidas": [],
            "qtd_vencidos": 0,
            "resumo_vencidos": "",
            "data_hora": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            "detalhes": "Nenhum débito vencido ou de competência anterior em aberto encontrado.",
        }
        try:
            if "emissao-guia-rapida" not in (self.page.url or ""):
                self.page.goto(
                    "https://fgtsdigital.sistema.gov.br/cobranca/#/gestao-guias/emissao-guia-rapida",
                    wait_until="domcontentloaded",
                )
                self._aguardar_carregamento_estabilizar(timeout_ms=10000)

            self._anexar_pendencias_vencidas(resultado, "", cnpj_fmt)
            if self._pagina_com_erro_429():
                resultado["status"] = "Erro - Rate Limit (429)"
                resultado["detalhes"] = "Portal retornou HTTP 429 (Too Many Requests) ao consultar débitos."
            elif resultado["qtd_vencidos"] > 0:
                resultado["status"] = f"Com Débitos Vencidos ({resultado['qtd_vencidos']})"
                resultado["valor_guia"] = sum(
                    float(p.get("valor_total", 0.0) or 0.0) for p in resultado["pendencias_vencidas"]
                )
                resultado["detalhes"] = f"⚠ EM ABERTO/VENCIDO: {resultado['resumo_vencidos']}"
            else:
                resultado["status"] = "Sem Débitos Vencidos / Em Aberto"
                resultado["detalhes"] = "Nenhum débito vencido ou de competência anterior em aberto encontrado."

            self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
            time.sleep(0.8)
            return resultado
        except Exception as e:
            logger.error(f"{cnpj_fmt}: Erro ao verificar débitos vencidos: {e}")
            resultado["status"] = "Erro - Rate Limit (429)" if self._pagina_com_erro_429() else "Erro Técnico"
            resultado["detalhes"] = str(e)
            try:
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
            except Exception:
                pass
            return resultado

    def emitir_guia_e_relatorios(
        self,
        cnpj: str,
        razao_social: str,
        competencia: str,
        fgts_esperado: float = 0.0,
        bloquear_se_divergente: bool = True,
        templates_nomes: Optional[Dict[str, str]] = None,
        apenas_conferir: bool = False,
        exigir_valor_esperado: bool = True,
        verificar_vencidos: bool = True,
    ) -> Dict[str, Any]:
        """
        Navega para a Gestão de Guias -> Emissão de Guia Rápida,
        seleciona a competência no dropdown, clica em pesquisar,
        valida o valor apurado contra o valor da folha (se fornecido),
        baixa os relatórios analíticos em PDF (FGTS e Consignado)
        e emite a Guia Rápida (GFD) com nomenclatura personalizável.
        Na dúvida não emite: sem valor esperado (se exigido), sem card Mensal
        identificado ou com PDF reprovado na validação de conteúdo.
        """
        cnpj_limpo = limpar_cnpj(cnpj)
        cnpj_fmt = formatar_cnpj(cnpj_limpo)
        self.ultima_rejeicao = ""
        self.reemissao_bloqueada = False
        validacao_rel = {"cnpj": cnpj_limpo, "competencia": competencia}
        caminhos = self._montar_caminhos_empresa(cnpj_limpo, razao_social, competencia, templates_nomes)
        pasta_empresa = caminhos["pasta_empresa"]
        nome_guia = caminhos["nome_guia"]
        nome_rel_fgts = caminhos["nome_rel_fgts"]
        nome_rel_cons = caminhos["nome_rel_cons"]

        resultado = {
            "cnpj": cnpj_limpo,
            "cnpj_formatado": cnpj_fmt,
            "razao_social": razao_social,
            "competencia": competencia,
            "status": "Iniciado",
            "valor_guia": 0.0,
            "fgts_esperado": fgts_esperado,
            "diferenca": 0.0,
            "arquivo_guia": "",
            "arquivo_relatorio": "",
            "pendencias_vencidas": [],
            "qtd_vencidos": 0,
            "resumo_vencidos": "",
            "data_hora": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            "detalhes": ""
        }

        try:
            # 1. Acessar menu Gestão de Guias -> Emissão de Guia Rápida
            logger.info(f"{cnpj_fmt}: Acessando Gestão de Guias...")
            if "emissao-guia-rapida" not in self.page.url:
                if not self._clicar_primeiro_disponivel(sel.CARD_GESTAO_GUIAS, timeout_ms=8000):
                    self.page.goto("https://fgtsdigital.sistema.gov.br/cobranca/#/gestao-guias/emissao-guia-rapida", wait_until="domcontentloaded")
                else:
                    self._aguardar_carregamento_estabilizar(timeout_ms=10000)
                    if not self._clicar_primeiro_disponivel(sel.CARD_GUIA_RAPIDA, timeout_ms=8000):
                        self.page.goto("https://fgtsdigital.sistema.gov.br/cobranca/#/gestao-guias/emissao-guia-rapida", wait_until="domcontentloaded")
                self._aguardar_carregamento_estabilizar(timeout_ms=15000)

            # 2. Selecionar competência e clicar em Pesquisar
            sucesso_pesquisa = self._selecionar_competencia_e_pesquisar(competencia)
            if not sucesso_pesquisa:
                logger.warning(f"{cnpj_fmt}: Primeira tentativa de pesquisa falhou. Tentando recarregar tela de emissão...")
                self.page.goto("https://fgtsdigital.sistema.gov.br/cobranca/#/gestao-guias/emissao-guia-rapida", wait_until="domcontentloaded")
                self._aguardar_carregamento_estabilizar(timeout_ms=15000)
                sucesso_pesquisa = self._selecionar_competencia_e_pesquisar(competencia)

            if not sucesso_pesquisa:
                msg = f"A tela de emissão de guia rápida não concluiu o carregamento para {competencia} (timeout/instabilidade no FGTS Digital)."
                logger.error(f"{cnpj_fmt}: {msg}")
                resultado["status"] = "Erro de Carregamento no Portal"
                resultado["detalhes"] = msg
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            # 3. Verifica mensagens de status/bloqueio (ex: COB0003 - Não há débitos de interesse)
            if self._elemento_visivel(sel.ALERTA_SEM_DEBITOS, timeout_ms=0):
                resultado["status"] = "Sem Débitos / Movimento"
                resultado["detalhes"] = "Não há débitos de interesse para o empregador (COB0003)."
                logger.info(f"{cnpj_fmt}: {resultado['status']}")
                
                if fgts_esperado > 0:
                    resultado["diferenca"] = -fgts_esperado
                    resultado["detalhes"] = f"Folha previa R$ {fgts_esperado:.2f}, mas o portal acusa 'Sem Débitos' (COB0003)."
                
                self._clicar_primeiro_disponivel(sel.BTN_FECHAR_AVISO, timeout_ms=2000)
                if verificar_vencidos:
                    self._anexar_pendencias_vencidas(resultado, competencia, cnpj_fmt)
                time.sleep(0.5)
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            if self._elemento_visivel(sel.ALERTA_ESOCIAL_PENDENTE, timeout_ms=0):
                resultado["status"] = "Pendente eSocial"
                resultado["detalhes"] = "Folha de pagamento ainda não transmitida ou fechada no eSocial."
                logger.warning(f"{cnpj_fmt}: {resultado['status']}")
                self._clicar_primeiro_disponivel(sel.BTN_FECHAR_AVISO, timeout_ms=2000)
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            # 4. Leitura e Validação do Valor Apurado (prioriza JSON interno da API; fallback para leitura da tela)
            container_mensal = self._obter_container_mensal(fgts_esperado=fgts_esperado)
            valor_api = self._extrair_valor_via_api(competencia)
            if valor_api is not None and valor_api > 0:
                valor_tela = valor_api
                logger.info(f"{cnpj_fmt}: Valor obtido via JSON interno da API: R$ {valor_tela:.2f}")
            else:
                valor_tela = self._extrair_valor_tela_fgts(container_mensal=container_mensal, fgts_esperado=fgts_esperado)
                if valor_tela == 0.0:
                    time.sleep(2.0)
                    container_mensal = self._obter_container_mensal(fgts_esperado=fgts_esperado)
                    valor_tela = self._extrair_valor_tela_fgts(container_mensal=container_mensal, fgts_esperado=fgts_esperado)

            resultado["valor_guia"] = valor_tela
            if verificar_vencidos:
                self._anexar_pendencias_vencidas(resultado, competencia, cnpj_fmt)

            # 5. Modo Apenas Conferir Valores (Auditoria sem emissão de guia)
            if apenas_conferir:
                if fgts_esperado > 0:
                    diferenca = valor_tela - fgts_esperado
                    resultado["diferenca"] = diferenca
                    if abs(diferenca) <= 0.02:
                        msg_conf = f"Valores Conferem (Iguais)! Relatório: R$ {fgts_esperado:.2f} | FGTS Digital: R$ {valor_tela:.2f}."
                        logger.info(f"{cnpj_fmt}: {msg_conf}")
                        resultado["status"] = "Conferido (Valores Iguais)"
                        resultado["detalhes"] = msg_conf
                    else:
                        msg_conf = (
                            f"DIVERGÊNCIA DE VALORES! "
                            f"Relatório: R$ {fgts_esperado:.2f} | FGTS Digital: R$ {valor_tela:.2f} | "
                            f"Diferença: R$ {diferenca:+.2f}."
                        )
                        logger.warning(f"{cnpj_fmt}: {msg_conf}")
                        resultado["status"] = "Divergência de Valores"
                        resultado["detalhes"] = msg_conf
                else:
                    msg_conf = f"Valor apurado no FGTS Digital: R$ {valor_tela:.2f} (sem valor de relatório para confronto)."
                    logger.info(f"{cnpj_fmt}: {msg_conf}")
                    resultado["status"] = "Valor Consultado"
                    resultado["detalhes"] = msg_conf

                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            # 5b. Travas de segurança antes de qualquer emissão
            if fgts_esperado <= 0 and exigir_valor_esperado:
                msg = (
                    f"Sem valor esperado (folha/relatório) para conferir o FGTS Digital (R$ {valor_tela:.2f}). "
                    f"Guia não emitida. Informe o valor na planilha ou desative a exigência em Parâmetros."
                )
                logger.warning(f"{cnpj_fmt}: {msg}")
                resultado["status"] = "Sem Valor de Referência (Não Emitida)"
                resultado["detalhes"] = msg
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            if container_mensal is None:
                msg = "Card da Guia Mensal não identificado na tela. Guia não emitida por segurança."
                logger.warning(f"{cnpj_fmt}: {msg}")
                resultado["status"] = "Card Mensal Não Identificado (Não Emitida)"
                resultado["detalhes"] = msg
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            # 6. Auditoria de Divergência contra Folha (Emissão Normal)
            if fgts_esperado > 0:
                diferenca = valor_tela - fgts_esperado
                resultado["diferenca"] = diferenca

                # Tolerância de 2 centavos para possíveis arredondamentos
                if bloquear_se_divergente and abs(diferenca) > 0.02:
                    msg_diverg = (
                        f"DIVERGÊNCIA DE VALORES DETECTADA! "
                        f"Folha/Relatório: R$ {fgts_esperado:.2f} | FGTS Digital: R$ {valor_tela:.2f} | Diferença: R$ {diferenca:+.2f}. "
                        f"Emissão da guia cancelada por segurança."
                    )
                    logger.warning(f"{cnpj_fmt}: {msg_diverg}")
                    resultado["status"] = "Divergência de Valores (Não Emitida)"
                    resultado["detalhes"] = msg_diverg

                    # Baixa os relatórios analíticos em PDF para auditoria contábil
                    arquivos_audit = []
                    caminho_rel_fgts_div = pasta_empresa / f"Divergencia_{nome_rel_fgts}"
                    if self._baixar_relatorio_pdf("FGTS", caminho_rel_fgts_div, container_mensal=container_mensal, validacao=validacao_rel):
                        arquivos_audit.append(caminho_rel_fgts_div.name)

                    try:
                        tem_consignado = False
                        if container_mensal:
                            tem_consignado = "consignado" in container_mensal.inner_text().lower()
                        if not tem_consignado:
                            tem_consignado = "consignado" in self.page.inner_text("body").lower()

                        if tem_consignado:
                            caminho_rel_cons_div = pasta_empresa / f"Divergencia_{nome_rel_cons}"
                            if self._baixar_relatorio_pdf("Consignado", caminho_rel_cons_div, container_mensal=container_mensal, validacao=validacao_rel):
                                arquivos_audit.append(caminho_rel_cons_div.name)
                    except Exception:
                        pass

                    if arquivos_audit:
                        resultado["arquivo_relatorio"] = ", ".join(arquivos_audit)

                    self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                    time.sleep(1.0)
                    return resultado

            # 5c. Verifica se a pasta de saída já possui PDF da guia para esta empresa/competência
            aviso_substituicao = ""
            caminho_guia_existente = pasta_empresa / nome_guia
            if valor_tela > 0:
                check_pasta = self._verificar_guia_existente_na_pasta(
                    caminho_guia_existente, cnpj_limpo, competencia, valor_tela
                )
                if check_pasta["existe"] and check_pasta["mesmo_valor"]:
                    resultado["status"] = "Sucesso - Guia Já Existente na Pasta (Mesmo Valor)"
                    resultado["arquivo_guia"] = caminho_guia_existente.name
                    caminho_rel_existente = pasta_empresa / nome_rel_fgts
                    if self.verificar_documento_baixado(caminho_rel_existente, {**validacao_rel, "tipo_relatorio": "fgts"})[0]:
                        resultado["arquivo_relatorio"] = caminho_rel_existente.name
                    resultado["detalhes"] = (
                        f"Guia já salva na pasta ({caminho_guia_existente.name}) confere com o valor R$ {valor_tela:.2f}. "
                        f"Nenhum novo arquivo foi gerado."
                    )
                    logger.info(f"{cnpj_fmt}: {resultado['detalhes']}")
                    self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                    time.sleep(1.0)
                    return resultado
                if check_pasta["existe"] and not check_pasta["mesmo_valor"]:
                    destino_ant = self._arquivar_guia_anterior(caminho_guia_existente)
                    if destino_ant:
                        aviso_substituicao = (
                            f" AVISO: {check_pasta['motivo']}; "
                            f"arquivo antigo movido para '_anteriores/{destino_ant.name}' e nova guia gerada."
                        )
                    else:
                        aviso_substituicao = f" AVISO: {check_pasta['motivo']}; nova guia gerada."
                    logger.warning(f"{cnpj_fmt}:{aviso_substituicao}")

            # 6. Download dos Relatórios Analíticos em PDF (FGTS e Consignado)
            arquivos_baixados = []
            relatorios_esperados: List[Tuple[str, Path, Dict[str, Any]]] = []
            caminho_rel_fgts = pasta_empresa / nome_rel_fgts
            relatorios_esperados.append(("FGTS", caminho_rel_fgts, {**validacao_rel, "tipo_relatorio": "fgts"}))
            if self._baixar_relatorio_pdf("FGTS", caminho_rel_fgts, container_mensal=container_mensal, validacao=validacao_rel):
                arquivos_baixados.append(caminho_rel_fgts.name)

            try:
                tem_consignado = False
                if container_mensal:
                    tem_consignado = "consignado" in container_mensal.inner_text().lower()
                if not tem_consignado:
                    tem_consignado = "consignado" in self.page.inner_text("body").lower()

                if tem_consignado:
                    caminho_rel_cons = pasta_empresa / nome_rel_cons
                    relatorios_esperados.append(("Consignado", caminho_rel_cons, {**validacao_rel, "tipo_relatorio": "consignado"}))
                    if self._baixar_relatorio_pdf("Consignado", caminho_rel_cons, container_mensal=container_mensal, validacao=validacao_rel):
                        arquivos_baixados.append(caminho_rel_cons.name)
            except Exception as e:
                logger.warning(f"{cnpj_fmt}: Falha ao verificar/baixar relatório consignado: {e}")

            if arquivos_baixados:
                resultado["arquivo_relatorio"] = ", ".join(arquivos_baixados)

            # 6b. Relatório reprovado na validação indica perfil/empresa errados: não emite a guia
            if self.ultima_rejeicao:
                resultado["status"] = "Falha na Validação do PDF (Relatório) - Guia Não Emitida"
                resultado["detalhes"] = (
                    f"Relatório baixado não confere com a empresa/competência ({self.ultima_rejeicao}). "
                    f"Guia não emitida por segurança; arquivo em '_rejeitados'."
                )
                logger.error(f"{cnpj_fmt}: {resultado['detalhes']}")
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            caminho_guia = pasta_empresa / nome_guia
            validacao_guia = {**validacao_rel, "valor": valor_tela}

            def _conferir_arquivos_pos_guia() -> Tuple[bool, str, List[str]]:
                """Confere fisicamente no disco se guia e relatórios esperados foram baixados e são válidos."""
                ok_g, mot_g = self.verificar_documento_baixado(caminho_guia, validacao_guia)
                rels_faltando: List[str] = []
                rels_confirmados: List[str] = []
                for tipo_rel, path_rel, val_rel in relatorios_esperados:
                    ok_r, mot_r = self.verificar_documento_baixado(path_rel, val_rel)
                    if ok_r:
                        rels_confirmados.append(path_rel.name)
                    else:
                        rels_faltando.append(f"{tipo_rel} ({mot_r})")
                if rels_confirmados:
                    resultado["arquivo_relatorio"] = ", ".join(rels_confirmados)
                return ok_g, mot_g, rels_faltando

            # 7a. Competência já tem guia aguardando pagamento: nunca reemite (ADR-0008).
            #     Reimprime a existente só se o valor da tela for o do relatório (mesma tolerância da ADR-0003).
            relacionadas = self._guias_relacionadas(container_mensal)
            if relacionadas:
                numeros = [(r.inner_text() or "").strip() for r in relacionadas]
                if len(relacionadas) > 1:
                    resultado["status"] = "Guia Existente - Mais de Uma Relacionada (Conferir no Portal)"
                    resultado["detalhes"] = (
                        f"A competência já tem {len(relacionadas)} guias aguardando pagamento ({', '.join(numeros)}). "
                        f"Nenhuma foi reimpressa ou emitida."
                    )
                elif fgts_esperado <= 0 or abs(valor_tela - fgts_esperado) > 0.02:
                    resultado["status"] = "Guia Existente sem Valor Conferido (Não Reimpressa)"
                    resultado["detalhes"] = (
                        f"Guia {numeros[0]} já emitida, mas o valor da tela (R$ {valor_tela:.2f}) não foi conferido "
                        f"com o relatório (R$ {fgts_esperado:.2f}). Nada foi reimpresso ou emitido."
                    )
                elif self._reimprimir_guia(relacionadas[0], caminho_guia, validacao_guia):
                    ok_g, mot_g, rels_faltando = _conferir_arquivos_pos_guia()
                    resultado["verificacao_downloads"] = {
                        "guia_confirmada": ok_g,
                        "relatorios_confirmados": [r for r in relatorios_esperados if r[1].name in (resultado.get("arquivo_relatorio") or "")],
                        "relatorios_faltando": rels_faltando,
                    }
                    if not ok_g:
                        resultado["status"] = "Falha na Verificação do PDF (Guia)"
                        resultado["detalhes"] = f"Guia {numeros[0]} reimpressa, mas arquivo não confirmado no disco: {mot_g}"
                    else:
                        resultado["status"] = "Sucesso - Guia Já Emitida (Reimpressa)"
                        resultado["arquivo_guia"] = caminho_guia.name
                        aviso_rel = f" (Aviso: relatório(s) não confirmado(s) no disco: {'; '.join(rels_faltando)})" if rels_faltando else ""
                        if rels_faltando:
                            logger.warning(f"{cnpj_fmt}: Guia reimpressa, mas faltou relatório no disco: {'; '.join(rels_faltando)}")
                        resultado["detalhes"] = (
                            f"Guia {numeros[0]} já estava emitida; reimpressa e validada (Valor: R$ {valor_tela:.2f}). "
                            f"Nenhuma guia nova foi gerada.{aviso_rel}{aviso_substituicao}"
                        )
                elif self.ultima_rejeicao:
                    resultado["status"] = "Divergência na Guia Existente (Conferir no Portal)"
                    resultado["detalhes"] = (
                        f"Guia {numeros[0]} já emitida não confere com o relatório ({self.ultima_rejeicao}). "
                        f"Arquivo em '_rejeitados'. Nenhuma guia nova foi gerada."
                    )
                elif self._pagina_com_erro_429():
                    resultado["status"] = "Erro - Rate Limit (429)"
                    resultado["detalhes"] = "Portal retornou HTTP 429 (Too Many Requests) durante reimpressão."
                else:
                    resultado["status"] = "Guia Existente - Falha na Reimpressão"
                    resultado["detalhes"] = f"Guia {numeros[0]} já emitida; a reimpressão não gerou download. Nenhuma guia nova foi gerada."
                logger.info(f"{cnpj_fmt}: {resultado['status']} - {resultado['detalhes']}")
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
                time.sleep(1.0)
                return resultado

            # 7b. Emissão da Guia (GFD)
            sucesso_guia = self._emitir_guia_gfd(caminho_guia, container_mensal=container_mensal, validacao=validacao_guia)
            if self.reemissao_bloqueada:
                resultado["status"] = "Guia Existente - Reemissão Bloqueada (Conferir no Portal)"
                resultado["detalhes"] = (
                    "O portal pediu 'Confirma nova emissão?' (a competência já tem guia). "
                    "O robô cancelou: nenhuma guia nova foi gerada."
                )
            elif sucesso_guia:
                ok_g, mot_g, rels_faltando = _conferir_arquivos_pos_guia()
                resultado["verificacao_downloads"] = {
                    "guia_confirmada": ok_g,
                    "relatorios_faltando": rels_faltando,
                }
                if not ok_g:
                    resultado["status"] = "Falha na Verificação do PDF (Guia)"
                    resultado["detalhes"] = f"Emissão concluída no portal, mas arquivo da guia não confirmado no disco: {mot_g}"
                else:
                    resultado["status"] = "Sucesso - Guia Emitida"
                    resultado["arquivo_guia"] = caminho_guia.name
                    aviso_rel = f" (Aviso: relatório(s) não confirmado(s) no disco: {'; '.join(rels_faltando)})" if rels_faltando else ""
                    if rels_faltando:
                        logger.warning(f"{cnpj_fmt}: Guia emitida, mas faltou relatório no disco: {'; '.join(rels_faltando)}")
                    resultado["detalhes"] = f"Guia GFD gerada, salva e validada (Valor: R$ {valor_tela:.2f}).{aviso_rel}{aviso_substituicao}"
            elif self.ultima_rejeicao:
                resultado["status"] = "Falha na Validação do PDF (Guia)"
                resultado["detalhes"] = (
                    f"A guia foi solicitada no portal, mas o PDF baixado não confere ({self.ultima_rejeicao}). "
                    f"Arquivo movido para '_rejeitados'. Conferir manualmente no FGTS Digital."
                )
            elif self._pagina_com_erro_429():
                resultado["status"] = "Erro - Rate Limit (429)"
                resultado["detalhes"] = "Portal retornou HTTP 429 (Too Many Requests) durante a emissão da guia."
            else:
                if arquivos_baixados:
                    resultado["status"] = "Relatórios Baixados (Guia Pendente)"
                    resultado["detalhes"] = "Relatórios em PDF baixados, mas houve timeout ou pendência ao baixar a GFD."
                else:
                    resultado["status"] = "Falha na Emissão"
                    resultado["detalhes"] = "Não foi possível concluir o download da Guia GFD."

            # 8. Retorno à tela de serviços para a próxima empresa
            self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
            time.sleep(1.0)
            return resultado

        except Exception as e:
            logger.error(f"{cnpj_fmt}: Erro durante processamento: {e}")
            if self._pagina_com_erro_429():
                resultado["status"] = "Erro - Rate Limit (429)"
                resultado["detalhes"] = f"HTTP 429 (Too Many Requests) no portal: {e}"
            else:
                resultado["status"] = "Erro Técnico"
                resultado["detalhes"] = str(e)
            try:
                self.page.goto("https://fgtsdigital.sistema.gov.br/portal/servicos", wait_until="domcontentloaded")
            except Exception:
                pass
            return resultado

    def processar_lote(
        self,
        empresas: List[Dict[str, Any]],
        competencia: str,
        callback_progresso: Optional[Callable[[int, int, Dict[str, Any]], None]] = None,
        bloquear_se_divergente: bool = True,
        apenas_conferir: bool = False,
        exigir_valor_esperado: bool = True,
        templates_nomes: Optional[Dict[str, str]] = None,
        callback_inicio: Optional[Callable[[int, int, Dict[str, Any]], None]] = None,
        evento_parar: Optional[threading.Event] = None,
        verificar_vencidos: bool = True,
        apenas_vencidos: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Itera sobre a lista de empresas, alternando perfis e emitindo as guias (ou apenas conferindo valores).
        Laço único usado pela interface e pela linha de comando:
          - callback_inicio(idx, total, empresa): antes de processar cada empresa;
          - callback_progresso(idx, total, resultado): depois de cada empresa;
          - evento_parar: se sinalizado, encerra antes da próxima empresa.
        """
        resultados = []
        total = len(empresas)
        max_tentativas_429 = max(1, int(getattr(settings, "FGTS_RATE_LIMIT_MAX_TENTATIVAS", 3)))

        modo_txt = (
            "VERIFICAÇÃO DE DÉBITOS VENCIDOS"
            if apenas_vencidos
            else ("CONFERÊNCIA DE VALORES" if apenas_conferir else "EMISSÃO EM LOTE")
        )
        logger.info(f"Iniciando [{modo_txt}] de {total} empresas para a competência {competencia or 'TODAS (Vencidos)'}...")

        self._evento_parar = evento_parar
        try:
            for idx, emp in enumerate(empresas, start=1):
                if evento_parar is not None and evento_parar.is_set():
                    logger.warning("Execução interrompida pelo usuário.")
                    break

                cnpj = emp["cnpj"]
                razao = emp["razao_social"]
                comp_empresa = emp.get("competencia") or competencia
                fgts_esperado = float(emp.get("fgts_esperado", 0.0) or 0.0)

                if callback_inicio:
                    try:
                        callback_inicio(idx, total, emp)
                    except Exception:
                        pass

                logger.info(f"[{idx}/{total}] Processando {emp['cnpj_formatado']} - {razao} (FGTS Esperado: R$ {fgts_esperado:.2f})...")

                # Pré-checagem na pasta de saída: se já existe PDF com o mesmo valor esperado, não gera outro nem acessa o portal
                if (
                    not apenas_vencidos
                    and not apenas_conferir
                    and fgts_esperado > 0
                    and hasattr(self, "_montar_caminhos_empresa")
                    and hasattr(self, "_verificar_guia_existente_na_pasta")
                ):
                    cnpj_limpo_emp = limpar_cnpj(cnpj)
                    caminhos_emp = self._montar_caminhos_empresa(cnpj_limpo_emp, razao, comp_empresa, templates_nomes)
                    check_pre = self._verificar_guia_existente_na_pasta(
                        caminhos_emp["caminho_guia"], cnpj_limpo_emp, comp_empresa, fgts_esperado
                    )
                    if check_pre["existe"] and check_pre["mesmo_valor"]:
                        rel_ok = self.verificar_documento_baixado(
                            caminhos_emp["caminho_rel_fgts"],
                            {"cnpj": cnpj_limpo_emp, "competencia": comp_empresa, "tipo_relatorio": "fgts"},
                        )[0]
                        res_existente = {
                            "cnpj": cnpj,
                            "cnpj_formatado": emp["cnpj_formatado"],
                            "razao_social": razao,
                            "competencia": comp_empresa,
                            "status": "Sucesso - Guia Já Existente na Pasta (Mesmo Valor)",
                            "valor_guia": fgts_esperado,
                            "fgts_esperado": fgts_esperado,
                            "diferenca": 0.0,
                            "arquivo_guia": caminhos_emp["nome_guia"],
                            "arquivo_relatorio": caminhos_emp["nome_rel_fgts"] if rel_ok else "",
                            "data_hora": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                            "detalhes": (
                                f"Guia já salva na pasta ({caminhos_emp['nome_guia']}) confere com o valor esperado "
                                f"R$ {fgts_esperado:.2f}. Portal não acessado; nenhum arquivo novo gerado."
                            ),
                        }
                        logger.info(f"[{idx}/{total}] {emp['cnpj_formatado']}: {res_existente['detalhes']}")
                        resultados.append(res_existente)
                        if callback_progresso:
                            try:
                                callback_progresso(idx, total, res_existente)
                            except Exception:
                                pass
                        continue
                    if check_pre["existe"] and not check_pre["mesmo_valor"]:
                        logger.warning(
                            f"[{idx}/{total}] {emp['cnpj_formatado']}: {check_pre['motivo']}. "
                            f"Acessando portal para gerar guia atualizada..."
                        )

                res: Dict[str, Any] = {}
                for tentativa_429 in range(1, max_tentativas_429 + 1):
                    if evento_parar is not None and evento_parar.is_set():
                        break

                    # Troca de perfil
                    troca = self.trocar_perfil(cnpj)
                    if not troca["sucesso"]:
                        res = {
                            "cnpj": cnpj,
                            "cnpj_formatado": emp["cnpj_formatado"],
                            "razao_social": razao,
                            "competencia": comp_empresa,
                            "status": troca.get("status", "Erro de Procuração"),
                            "valor_guia": 0.0,
                            "fgts_esperado": fgts_esperado,
                            "diferenca": 0.0,
                            "arquivo_guia": "",
                            "arquivo_relatorio": "",
                            "data_hora": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                            "detalhes": troca.get("motivo", "Procuração não disponível")
                        }
                        if hasattr(self, "_pagina_com_erro_429") and self._pagina_com_erro_429():
                            res["status"] = "Erro - Rate Limit (429)"
                    else:
                        if apenas_vencidos:
                            res = self.verificar_apenas_vencidos_empresa(cnpj, razao)
                        else:
                            # Emite a guia e relatórios ou apenas confere valores
                            kwargs_emissao = {
                                "fgts_esperado": fgts_esperado,
                                "bloquear_se_divergente": bloquear_se_divergente,
                                "templates_nomes": templates_nomes,
                                "apenas_conferir": apenas_conferir,
                                "exigir_valor_esperado": exigir_valor_esperado,
                            }
                            if not verificar_vencidos:
                                kwargs_emissao["verificar_vencidos"] = False
                            res = self.emitir_guia_e_relatorios(
                                cnpj,
                                razao,
                                comp_empresa,
                                **kwargs_emissao,
                            )

                    pagina_429 = hasattr(self, "_pagina_com_erro_429") and self._pagina_com_erro_429()
                    if res.get("status") == "Erro - Rate Limit (429)" or pagina_429:
                        if tentativa_429 < max_tentativas_429 and hasattr(self, "_tratar_rate_limit_se_necessario"):
                            self._tratar_rate_limit_se_necessario(
                                tentativa=tentativa_429,
                                contexto=emp["cnpj_formatado"]
                            )
                            if evento_parar is not None and evento_parar.is_set():
                                break
                            continue
                        res["status"] = "Erro - Rate Limit (429)"
                        res["detalhes"] = (
                            f"Portal FGTS Digital retornou HTTP 429 (Too Many Requests) após "
                            f"{max_tentativas_429} tentativa(s). Aguarde alguns minutos antes de retomar."
                        )
                    break

                if res:
                    if res.get("resumo_vencidos") and "EM ABERTO/VENCIDO" not in (res.get("detalhes") or ""):
                        det = (res.get("detalhes") or "").strip()
                        aviso_v = f"⚠ EM ABERTO/VENCIDO: {res['resumo_vencidos']}"
                        res["detalhes"] = f"{det} | {aviso_v}" if det else aviso_v
                    resultados.append(res)

                if callback_progresso and res:
                    try:
                        callback_progresso(idx, total, res)
                    except Exception:
                        pass

                # Intervalo amigável com jitter entre empresas para evitar HTTP 429
                if idx < total:
                    if hasattr(self, "_intervalo_entre_empresas") and hasattr(self, "_esperar_com_cancelamento"):
                        pausa = self._intervalo_entre_empresas()
                        if not self._esperar_com_cancelamento(pausa):
                            logger.warning("Execução interrompida pelo usuário durante pausa entre empresas.")
                            break
                    else:
                        time.sleep(0.1)
        finally:
            self._evento_parar = None

        logger.info(f"Lote concluído: {len(resultados)} de {total} empresas processadas.")
        return resultados
