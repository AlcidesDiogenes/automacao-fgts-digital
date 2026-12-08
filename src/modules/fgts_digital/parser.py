"""
Módulo de tratamento e formatação de dados para o FGTS Digital.
Inclui sanitização de CNPJ, validação de competência e formatação de valores.
"""

import re
from typing import Tuple, Optional


def limpar_cnpj(cnpj: str) -> str:
    """Remove pontuação e caracteres não numéricos do CNPJ."""
    if not cnpj:
        return ""
    numeros = re.sub(r"\D", "", str(cnpj)).strip()
    # Se já tiver entre 11 e 14 dígitos, completa com zeros à esquerda
    if 11 <= len(numeros) <= 14:
        return numeros.zfill(14)
    return numeros


def formatar_cnpj(cnpj: str) -> str:
    """Formata CNPJ limpo para o padrão XX.XXX.XXX/XXXX-XX."""
    num = limpar_cnpj(cnpj)
    if len(num) != 14:
        return num
    return f"{num[:2]}.{num[2:5]}.{num[5:8]}/{num[8:12]}-{num[12:]}"


def validar_cnpj(cnpj: str) -> bool:
    """Validação básica de formato de CNPJ (14 dígitos numéricos não repetidos)."""
    if not cnpj or len(str(cnpj).strip()) < 11:
        return False
    num = limpar_cnpj(cnpj)
    if len(num) != 14:
        return False
    # Verifica se não são todos dígitos repetidos
    if len(set(num)) == 1:
        return False
    return True


_MESES_MAP = {
    "jan": 1, "janeiro": 1,
    "fev": 2, "fevereiro": 2,
    "mar": 3, "marco": 3,
    "abr": 4, "abril": 4,
    "mai": 5, "maio": 5,
    "jun": 6, "junho": 6,
    "jul": 7, "julho": 7,
    "ago": 8, "agosto": 8,
    "set": 9, "setembro": 9,
    "out": 10, "outubro": 10,
    "nov": 11, "novembro": 11,
    "dez": 12, "dezembro": 12,
}


def _normalizar_ano(ano_raw: int) -> int:
    return 2000 + ano_raw if ano_raw < 100 else ano_raw


def normalizar_competencia(valor) -> Optional[str]:
    """
    Converte a competência digitada (ou lida da planilha) para "MM/AAAA".
    Aceita qualquer formato comum: MM/AAAA, M/AAAA, MM-AAAA, MM.AAAA, MM_AAAA, MM AAAA,
    MM/AA, M/AA, MMAAAA, MAAAA, MMAA, AAAA/MM, AAAA-MM, AAAAMM, mês por extenso/abreviado
    ("nov/2026", "novembro 2026", "março/26") e data do Excel ("AAAA-MM-DD").
    Retorna None se for inválida.
    """
    texto = str(valor if valor is not None else "").strip()
    if not texto:
        return None

    mes: Optional[int] = None
    ano: Optional[int] = None

    # 1. Data ISO do Excel ("2026-09-01" ou "2026-09-01 00:00:00")
    m_iso_data = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:[ T]\d{2}:\d{2}:\d{2})?", texto)
    if m_iso_data:
        ano, mes = int(m_iso_data.group(1)), int(m_iso_data.group(2))
    else:
        # 2. Mês por extenso ou abreviado (com ou sem acento, ex.: "nov/2026", "março 26")
        texto_ascii = (
            texto.lower()
            .replace("ç", "c")
            .replace("á", "a").replace("à", "a").replace("ã", "a").replace("â", "a")
            .replace("é", "e").replace("ê", "e")
            .replace("í", "i")
            .replace("ó", "o").replace("ô", "o").replace("õ", "o")
            .replace("ú", "u")
        )
        m_txt = re.fullmatch(r"([a-z]+)\s*(?:de)?\s*[/.\-_, ]*\s*(\d{2}|\d{4})", texto_ascii)
        if not m_txt:
            m_txt_inv = re.fullmatch(r"(\d{2}|\d{4})\s*[/.\-_, ]*\s*([a-z]+)", texto_ascii)
            if m_txt_inv and m_txt_inv.group(2) in _MESES_MAP:
                mes = _MESES_MAP[m_txt_inv.group(2)]
                ano = _normalizar_ano(int(m_txt_inv.group(1)))
        elif m_txt.group(1) in _MESES_MAP:
            mes = _MESES_MAP[m_txt.group(1)]
            ano = _normalizar_ano(int(m_txt.group(2)))

        # 3. Ano 4 dígitos antes do mês com separador ("2026/11", "2026-11", "2026 11")
        if mes is None:
            m_ano_pri = re.fullmatch(r"(\d{4})\s*[/.\-_, ]\s*(\d{1,2})", texto)
            if m_ano_pri:
                ano, mes = int(m_ano_pri.group(1)), int(m_ano_pri.group(2))

        # 4. Mês + separador + ano de 2 ou 4 dígitos ("11/2026", "9-2026", "11 26", "11,2026")
        if mes is None:
            m_br = re.fullmatch(r"(\d{1,2})\s*[/.\-_, ]\s*(\d{2}|\d{4})", texto)
            if m_br:
                mes = int(m_br.group(1))
                ano = _normalizar_ano(int(m_br.group(2)))

        # 5. Apenas dígitos ("112026", "92026", "202611", "1126", "926")
        if mes is None and re.fullmatch(r"\d{3,6}", texto):
            if len(texto) == 6:
                ano_pref = int(texto[:4])
                mes_suf = int(texto[4:])
                if 2000 <= ano_pref <= 2100 and 1 <= mes_suf <= 12:
                    ano, mes = ano_pref, mes_suf
                else:
                    mes, ano = int(texto[:2]), int(texto[2:])
            elif len(texto) == 5:
                mes, ano = int(texto[0]), int(texto[1:])
            elif len(texto) == 4:
                mes, ano = int(texto[:2]), _normalizar_ano(int(texto[2:]))
            elif len(texto) == 3:
                mes, ano = int(texto[0]), _normalizar_ano(int(texto[1:]))

    if mes is None or ano is None or not (1 <= mes <= 12 and 2000 <= ano <= 2100):
        return None
    return f"{mes:02d}/{ano}"


def sanitizar_nome_arquivo(nome: str) -> str:
    """Remove caracteres inválidos para nomes de arquivos no Windows."""
    return re.sub(r'[\\/*?:"<>|]', "", nome).strip()


def converter_valor_br(valor_str: str) -> float:
    """Converte string monetária brasileira ('R$ 1.250,45' ou '1.250,45') para float."""
    if not valor_str:
        return 0.0
    limpo = re.sub(r"[^\d,\.]", "", str(valor_str))
    # Remove pontos de milhar e substitui vírgula por ponto
    limpo = limpo.replace(".", "").replace(",", ".")
    try:
        return float(limpo)
    except ValueError:
        return 0.0


def formatar_nome_documento(template: str, contexto: dict) -> str:
    """
    Formata o nome de um documento com base em um padrão customizável.
    Suporta tags (com ou sem chaves, maiúsculas ou minúsculas):
      - Competencia / {competencia} -> ex: 09-2026
      - CNPJ / {cnpj}               -> ex: 11444777000161
      - Empresa / {empresa} / Razao -> ex: ALFA COMERCIO FICTICIO LTDA
    Garante terminação em .pdf e sanitiza contra caracteres proibidos pelo Windows.
    """
    comp = str(contexto.get("competencia", "")).replace("/", "-").strip()
    cnpj = limpar_cnpj(str(contexto.get("cnpj", "")))
    razao = sanitizar_nome_arquivo(str(contexto.get("razao_social", "")))[:35].strip()

    resultado = template

    # Substituição flexível de variáveis: entre chaves em qualquer posição, ou sem chaves
    # apenas como palavra isolada (não altera 'Comprovante', 'Empresarial' etc.).
    # '_', '-', espaço e dígitos contam como separadores (ex.: 'FGTS_Competencia_CNPJ').
    def _tag(nome: str) -> str:
        return rf"\{{{nome}\}}|(?<![^\W\d_]){nome}(?![^\W\d_])"

    resultado = re.sub(_tag(r"compet[êe]ncia"), comp, resultado, flags=re.IGNORECASE)
    resultado = re.sub(_tag(r"comp"), comp, resultado, flags=re.IGNORECASE)
    resultado = re.sub(_tag(r"cnpj"), cnpj, resultado, flags=re.IGNORECASE)
    resultado = re.sub(_tag(r"empresa"), razao, resultado, flags=re.IGNORECASE)
    resultado = re.sub(_tag(r"raz[aã]o"), razao, resultado, flags=re.IGNORECASE)

    # Limpeza de múltiplos espaços
    resultado = re.sub(r"\s+", " ", resultado).strip(" -_")

    # Garante extensão .pdf
    if not resultado.lower().endswith(".pdf"):
        resultado += ".pdf"

    return sanitizar_nome_arquivo(resultado)


def extrair_valor_fgts_de_texto(texto: str, fgts_esperado: float = 0.0) -> float:
    """
    Extrai o valor monetário da Guia Rápida MENSAL a partir do texto renderizado na tela.
    Suporta múltiplos blocos Mensais (ex: folha geral e folha complementar/avulsa),
    selecionando o bloco que corresponde ao valor esperado (fgts_esperado) ou o de maior valor.
    Prioriza a seção/bloco exclusivo da guia Mensal para evitar falsas divergências
    quando o cliente possui guias rescisórias não pagas (ou outros débitos)
    que são somadas no 'Total Devedor' no topo da página.
    """
    if not texto:
        return 0.0

    # 1. Localiza todos os inícios de blocos 'Mensal - Vencimento' na tela
    posicoes_mensal = [m.start() for m in re.finditer(r"Mensal\s*-\s*Vencimento", texto, re.IGNORECASE)]

    if posicoes_mensal:
        blocos_valores = []
        for i, pos_inicio in enumerate(posicoes_mensal):
            # O bloco vai até o próximo cabeçalho Mensal, ou até o fim
            pos_fim = posicoes_mensal[i + 1] if i + 1 < len(posicoes_mensal) else len(texto)
            bloco = texto[pos_inicio:pos_fim]

            # Corta se encontrar Rescisória ou Total Devedor dentro do trecho
            m_corte = re.search(r"\n\s*(?:Rescisória|Total Devedor)\s*-", bloco[25:], re.IGNORECASE)
            if m_corte:
                bloco = bloco[:m_corte.start() + 25]

            val = 0.0
            # 1a. Procura por 'Total Guia' dentro do bloco (ex: 'Total Guia 12.345,67')
            m_total_guia = re.search(r"Total\s*Guia[^\d]*(\d{1,3}(?:\.\d{3})*,\d{2})", bloco, re.IGNORECASE)
            if m_total_guia:
                val = converter_valor_br(m_total_guia.group(1))

            # 1b. Fallback: procura pela última ocorrência de 'Total' no bloco
            if val == 0.0:
                matches_totais = re.findall(r"Total[^\d]*(\d{1,3}(?:\.\d{3})*,\d{2})", bloco, re.IGNORECASE)
                if matches_totais:
                    val = converter_valor_br(matches_totais[-1])

            if val > 0:
                blocos_valores.append(val)

        if blocos_valores:
            if fgts_esperado > 0:
                # Escolhe o valor que tem menor diferença com o valor esperado
                blocos_valores.sort(key=lambda v: abs(v - fgts_esperado))
                return blocos_valores[0]
            else:
                # Se não houver valor esperado, pega o de maior valor (folha principal)
                return max(blocos_valores)

    # 2. Se não encontrou cabeçalho Mensal explícito, busca 'Total Guia' na página geral
    m_guia = re.search(r"Total\s*Guia[^\d]*(\d{1,3}(?:\.\d{3})*,\d{2})", texto, re.IGNORECASE)
    if m_guia:
        val = converter_valor_br(m_guia.group(1))
        if val > 0:
            return val

    # 3. Fallback: 'Total Devedor' na página geral (apenas se 'Total Guia' não existir)
    m_devedor = re.search(r"Total\s*Devedor[^\d]*(\d{1,3}(?:\.\d{3})*,\d{2})", texto, re.IGNORECASE)
    if m_devedor:
        val = converter_valor_br(m_devedor.group(1))
        if val > 0:
            return val

    # 4. Fallback genérico: busca qualquer padrão monetário associado a 'Total'
    matches = re.findall(r"Total[^\d]*(\d{1,3}(?:\.\d{3})*,\d{2})", texto, re.IGNORECASE)
    if matches:
        return converter_valor_br(matches[-1])

    return 0.0

