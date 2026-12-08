"""
Regras de prazo de entrega da DCTFWeb, verificação de atraso e detecção de MAED.
Regra oficial: IN RFB nº 2.248/2025 (último dia útil do mês seguinte ao fato gerador).
Regra interna configurável: dia 15 do mês seguinte (alerta antecipado do escritório).
"""

import calendar
import re
from datetime import date, datetime
from typing import Any, Dict, Optional, Tuple


def ultimo_dia_util_mes(ano: int, mes: int) -> date:
    """Retorna o último dia útil (segunda a sexta) do mês/ano informado."""
    ultimo_dia = calendar.monthrange(ano, mes)[1]
    d = date(ano, mes, ultimo_dia)
    while d.weekday() >= 5:  # 5 = sábado, 6 = domingo
        d = date(d.year, d.month, d.day - 1)
    return d


def calcular_prazo_dctfweb(competencia: str, modo_prazo: str = "dia_15") -> Optional[date]:
    """
    Calcula a data-limite de transmissão da DCTFWeb para a competência MM/AAAA.
    - modo_prazo == "dia_15": dia 15 do mês seguinte (regra interna preventiva).
    - modo_prazo == "ultimo_dia_util": último dia útil do mês seguinte (IN RFB 2.248/2025).
    """
    m = re.match(r"^\s*(\d{1,2})[/-](\d{4})\s*$", competencia or "")
    if not m:
        return None
    mes = int(m.group(1))
    ano = int(m.group(2))
    if not (1 <= mes <= 12):
        return None

    mes_seg = 1 if mes == 12 else mes + 1
    ano_seg = ano + 1 if mes == 12 else ano

    if modo_prazo == "ultimo_dia_util":
        return ultimo_dia_util_mes(ano_seg, mes_seg)
    return date(ano_seg, mes_seg, 15)


def parse_data_transmissao(texto: str) -> Optional[date]:
    """Extrai a data de 'dd/mm/aaaa hh:mm:ss' ou 'dd/mm/aaaa'."""
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", texto or "")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(0), "%d/%m/%Y").date()
    except ValueError:
        return None


def avaliar_situacao_prazo_e_maed(
    competencia: str,
    situacao: str,
    data_transmissao_str: str = "",
    texto_linha: str = "",
    acoes_linha: Optional[list] = None,
    modo_prazo: str = "dia_15",
    hoje: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Avalia se a declaração foi transmitida, se está no prazo, em atraso ou com indício de MAED.
    Retorna dict com: transmitida, status_prazo, tem_maed, alerta_texto.
    """
    hoje_ref = hoje or date.today()
    sit_low = (situacao or "").strip().lower()
    transmitida = sit_low == "ativa"

    prazo_interno = calcular_prazo_dctfweb(competencia, "dia_15")
    prazo_legal = calcular_prazo_dctfweb(competencia, "ultimo_dia_util")
    prazo_alvo = prazo_legal if modo_prazo == "ultimo_dia_util" else prazo_interno

    # Verifica menção explícita a MAED no texto ou botões/títulos da linha
    fontes_maed = [texto_linha or ""]
    for ac in acoes_linha or []:
        if isinstance(ac, dict):
            fontes_maed.append(f"{ac.get('title', '')} {ac.get('id', '')} {ac.get('text', '')}")
        else:
            fontes_maed.append(str(ac))
    blob = " ".join(fontes_maed).upper()
    maed_explicita = bool(re.search(r"\bMAED\b|MULTA\s+POR\s+ATRASO|NOTIFICA[ÇC][ÃA]O\s+DE\s+LAN[ÇC]AMENTO", blob))

    dt_trans = parse_data_transmissao(data_transmissao_str)

    if not transmitida:
        if "andamento" in sit_low:
            if prazo_alvo and hoje_ref > prazo_alvo:
                return {
                    "transmitida": False,
                    "status_prazo": "ATRASADA_NAO_TRANSMITIDA",
                    "tem_maed": maed_explicita,
                    "alerta_texto": f"Em andamento após {prazo_alvo.strftime('%d/%m/%Y')} (risco de MAED)",
                }
            limite_fmt = prazo_alvo.strftime("%d/%m/%Y") if prazo_alvo else "-"
            return {
                "transmitida": False,
                "status_prazo": "PENDENTE_NO_PRAZO",
                "tem_maed": maed_explicita,
                "alerta_texto": f"Em andamento (não transmitida · prazo {limite_fmt})",
            }
        return {
            "transmitida": False,
            "status_prazo": "NAO_ENCONTRADA",
            "tem_maed": maed_explicita,
            "alerta_texto": situacao or "Declaração não encontrada",
        }

    # Transmitida (Ativa)
    atraso_legal = bool(dt_trans and prazo_legal and dt_trans > prazo_legal)
    atraso_interno = bool(dt_trans and prazo_interno and dt_trans > prazo_interno)

    if maed_explicita:
        return {
            "transmitida": True,
            "status_prazo": "COM_MAED",
            "tem_maed": True,
            "alerta_texto": "MAED detectada na DCTFWeb",
        }
    if atraso_legal:
        return {
            "transmitida": True,
            "status_prazo": "TRANSMITIDA_EM_ATRASO",
            "tem_maed": True,
            "alerta_texto": f"Transmitida após prazo legal ({prazo_legal.strftime('%d/%m/%Y')}) — verificar MAED",
        }
    if modo_prazo == "dia_15" and atraso_interno:
        return {
            "transmitida": True,
            "status_prazo": "TRANSMITIDA_APOS_DIA_15",
            "tem_maed": False,
            "alerta_texto": f"Transmitida após dia 15 ({dt_trans.strftime('%d/%m/%Y')}), dentro do prazo RFB",
        }
    return {
        "transmitida": True,
        "status_prazo": "NO_PRAZO",
        "tem_maed": False,
        "alerta_texto": "Transmitida no prazo",
    }


def periodo_mes_para_filtro(competencia: str) -> Tuple[str, str]:
    """Converte '11/2026' em ('01/11/2026', '30/11/2026') para os filtros da DCTFWeb."""
    m = re.match(r"^\s*(\d{1,2})[/-](\d{4})\s*$", competencia or "")
    if not m:
        raise ValueError(f"Competência inválida para DCTFWeb: {competencia!r}")
    mes, ano = int(m.group(1)), int(m.group(2))
    ultimo = calendar.monthrange(ano, mes)[1]
    return f"01/{mes:02d}/{ano}", f"{ultimo:02d}/{mes:02d}/{ano}"
