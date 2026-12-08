"""
Parser de relatórios PDF "APURAÇÃO DE TRIBUTOS FEDERAIS" (Domínio Sistemas / Thomson Reuters).
Extrai empresas/empregadores (CNPJ ou CPF), competência, INSS (Segurados, Empresa/RAT, Terceiros),
IRRF Folha e Total saldo a recolher utilizando aritmética decimal exata.
"""

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional

from pypdf import PdfReader

from src.utils.logger import logger

_RE_CNPJ = re.compile(r"(\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2})")
_RE_CPF = re.compile(r"(\d{3}\.\d{3}\.\d{3}-\d{2})")
_RE_MOEDA = re.compile(r"(\d{1,3}(?:\.\d{3})*,\d{2})")
_RE_COMP = re.compile(r"\b(\d{2}/\d{4})\b")


def limpar_documento(doc: str) -> str:
    """Remove toda formatação de CNPJ/CPF, mantendo apenas dígitos."""
    return re.sub(r"\D", "", doc or "")


def formatar_documento(doc: str) -> str:
    """Formata 14 dígitos como CNPJ ou 11 dígitos como CPF."""
    d = limpar_documento(doc)
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    return doc.strip()


def documentos_equivalentes(doc_a: str, doc_b: str) -> bool:
    """
    Compara dois documentos (CNPJ ou CPF).
    Trata CPF preenchido com '000' pelo ExcelManager (14 dígitos) e a peculiaridade
    da DCTFWeb onde CPFs aparecem como '000.XXX.XXX-YY'.
    """
    a = limpar_documento(doc_a)
    b = limpar_documento(doc_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if a.lstrip("0") == b.lstrip("0") and len(a.lstrip("0")) >= 8:
        return True
    # Normaliza CPF que foi preenchido para 14 dígitos com '000' à esquerda
    a_11 = a[3:] if len(a) == 14 and a.startswith("000") else a
    b_11 = b[3:] if len(b) == 14 and b.startswith("000") else b
    if a_11 == b_11:
        return True
    if len(a_11) == 11 and len(b_11) == 11:
        if a_11.startswith("000") and not b_11.startswith("000"):
            return a_11[3:9] == b_11[0:6] and a_11[9:] == b_11[9:]
        if b_11.startswith("000") and not a_11.startswith("000"):
            return b_11[3:9] == a_11[0:6] and b_11[9:] == a_11[9:]
    return False


def converter_decimal_br(texto: str) -> Decimal:
    """Converte valor monetário no padrão brasileiro ('17.905,89') para Decimal exato."""
    limpo = (texto or "").strip().replace(".", "").replace(",", ".")
    if not limpo:
        return Decimal("0.00")
    try:
        return Decimal(limpo).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


class TributosFederaisParser:
    """Extrai os valores de INSS/IRRF do relatório PDF 'APURAÇÃO DE TRIBUTOS FEDERAIS'."""

    @staticmethod
    def eh_relatorio_tributos_federais(texto: str) -> bool:
        """Verifica se o texto extraído pertence ao relatório de Apuração de Tributos Federais."""
        cab = (texto or "").upper()
        return "APURAÇÃO DE TRIBUTOS FEDERAIS" in cab or "APURACAO DE TRIBUTOS FEDERAIS" in cab

    @staticmethod
    def parse_texto_pagina(texto: str) -> Optional[Dict[str, Any]]:
        """Extrai os dados estruturados de uma página do relatório de Apuração de Tributos Federais."""
        if not texto or not texto.strip():
            return None

        linhas = [ln.strip() for ln in texto.splitlines() if ln.strip()]

        # 1. Documento (CNPJ ou CPF)
        m_cnpj = _RE_CNPJ.search(texto)
        m_cpf = _RE_CPF.search(texto)
        if m_cnpj:
            doc_fmt = m_cnpj.group(1)
            tipo_doc = "CNPJ"
        elif m_cpf:
            doc_fmt = m_cpf.group(1)
            tipo_doc = "CPF"
        else:
            return None
        doc_limpo = limpar_documento(doc_fmt)

        # 2. Razão social / Nome e código
        razao = ""
        for ln in linhas:
            low_ln = ln.lower()
            if low_ln.startswith("empresa:"):
                razao = ln.split(":", 1)[1].strip()
                break
            if low_ln.endswith("empresa:"):
                razao = re.sub(r"Empresa:\s*$", "", ln, flags=re.IGNORECASE).strip()
                break
        if not razao:
            for ln in linhas:
                if re.match(r"^\d{1,5}\s*-\s*.+", ln):
                    razao = re.sub(r"Empresa:\s*$", "", ln, flags=re.IGNORECASE).strip()
                    break
        if not razao:
            razao = f"{tipo_doc} {doc_fmt}"

        # 3. Competência e tipo de cálculo
        competencia = ""
        calculo = "Folha Mensal"
        for ln in linhas:
            low = ln.lower()
            if "competência:" in low or "competencia:" in low:
                m_comp = _RE_COMP.search(ln)
                if m_comp:
                    competencia = m_comp.group(1)
            elif "cálculo:" in low or "calculo:" in low:
                parte = ln.split(":", 1)[1].strip()
                # Remove eventual horário colado na mesma linha (ex: "Folha Mensal 16:03:29")
                calculo = re.sub(r"\s+\d{2}:\d{2}:\d{2}.*$", "", parte).strip() or "Folha Mensal"
        if not competencia:
            m_comp = _RE_COMP.search(texto)
            if m_comp:
                competencia = m_comp.group(1)

        # 4. Valores de Saldo a recolher (último valor monetário de cada linha de encargo)
        inss_segurados = Decimal("0.00")
        inss_empresa_rat = Decimal("0.00")
        inss_terceiros = Decimal("0.00")
        irrf_folha = Decimal("0.00")
        total_saldo_recolher: Optional[Decimal] = None

        for ln in linhas:
            low = ln.lower()
            vals = _RE_MOEDA.findall(ln)
            if not vals:
                continue
            if "total saldo" in low and "recolher" in low:
                total_saldo_recolher = converter_decimal_br(vals[-1])
                continue

            # No pypdf (Domínio/Crystal Reports), os valores à esquerda do rótulo trazem
            # [..., Retenções, Saldo a recolher] e o valor à direita é o Valor bruto.
            saldo_linha: Optional[Decimal] = None
            for chave in ("inss segurados", "inss empresa", "inss terceiros", "irrf folha"):
                idx_chave = low.find(chave)
                if idx_chave != -1:
                    vals_antes = _RE_MOEDA.findall(ln[:idx_chave])
                    saldo_linha = converter_decimal_br(vals_antes[-1] if vals_antes else vals[-1])
                    break
            if saldo_linha is None:
                continue

            if "inss segurados" in low:
                inss_segurados += saldo_linha
            elif "inss empresa" in low:
                inss_empresa_rat += saldo_linha
            elif "inss terceiros" in low:
                inss_terceiros += saldo_linha
            elif "irrf folha" in low:
                irrf_folha += saldo_linha

        inss_total = (inss_segurados + inss_empresa_rat + inss_terceiros).quantize(Decimal("0.01"))
        soma_calculada = (inss_total + irrf_folha).quantize(Decimal("0.01"))
        if total_saldo_recolher is None:
            total_saldo_recolher = soma_calculada

        return {
            "selecionado": True,
            "tipo_doc": tipo_doc,
            "documento": doc_fmt,
            "documento_limpo": doc_limpo,
            "razao_social": razao,
            "competencia": competencia,
            "calculo": calculo,
            "inss_segurados": float(inss_segurados),
            "inss_empresa_rat": float(inss_empresa_rat),
            "inss_terceiros": float(inss_terceiros),
            "inss_total": float(inss_total),
            "irrf_folha": float(irrf_folha),
            "total_geral": float(total_saldo_recolher),
            "total_recolher_decimal": total_saldo_recolher,
            # Chaves de compatibilidade com a grade da aba Folha (UI)
            "fgts_mensal": float(inss_total),
            "consignado": float(irrf_folha),
            "fgts_rescisorio": 0.0,
            "outros_encargos": 0.0,
            "total_fgts": float(total_saldo_recolher),
            "origem_relatorio": "tributos_federais",
        }

    @staticmethod
    def parse_pdf(pdf_path: Path) -> List[Dict[str, Any]]:
        """Lê todas as páginas de um PDF 'APURAÇÃO DE TRIBUTOS FEDERAIS' e consolida por documento."""
        caminho = Path(pdf_path)
        if not caminho.exists():
            raise FileNotFoundError(f"Arquivo não encontrado: {caminho}")

        reader = PdfReader(str(caminho))
        por_doc: Dict[str, Dict[str, Any]] = {}

        for page in reader.pages:
            texto = page.extract_text() or ""
            item = TributosFederaisParser.parse_texto_pagina(texto)
            if not item:
                continue
            chave = item["documento_limpo"]
            if chave not in por_doc:
                por_doc[chave] = item
            else:
                atual = por_doc[chave]
                for campo in ("inss_segurados", "inss_empresa_rat", "inss_terceiros", "inss_total", "irrf_folha", "total_geral"):
                    atual[campo] = float(
                        (Decimal(str(atual[campo])) + Decimal(str(item[campo]))).quantize(Decimal("0.01"))
                    )
                atual["total_recolher_decimal"] = Decimal(str(atual["total_geral"])).quantize(Decimal("0.01"))

        resultado = list(por_doc.values())
        logger.info(f"Parser Tributos Federais extraiu {len(resultado)} empresa(s) de '{caminho.name}'.")
        return resultado
