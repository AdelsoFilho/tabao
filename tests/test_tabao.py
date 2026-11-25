"""
Testes do TáBão.

Os testes de chave e de extração usam dados de um cupom fiscal real
(CEMA CENTRAL MINEIRA ATACADISTA, 15/05/2026), o que garante que o pipeline
funciona com o formato que a SEFAZ realmente emite, e não com um exemplo
inventado.
"""

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tabao import chave as mod_chave
from tabao import estatistica as est
from tabao import categorias as cat
from tabao import produtos as prod
from tabao import sefaz
from tabao.cesta import montar_ranking
from tabao.modelos import PrecoObservado
from tabao.qrcode_nfce import QRCodeInvalidoError, interpretar_url
from tabao.repositorio import FilaProcessamento, Repositorio, matriz_precos

# Cupom real usado como referência em todo o arquivo.
CHAVE_REAL = "52260503083231004191652170000092211671742645"
FIXTURE = Path(__file__).parent / "fixtures" / "cupom_cema_15-05-2026.html"
# Página realmente devolvida pelo portal da SEFAZ-GO para esta nota.
FIXTURE_REAL = Path(__file__).parent / "fixtures" / "danfe_real.html"
ENVELOPE_REAL = Path(__file__).parent / "fixtures" / "real_html.html"


# --------------------------------------------------------------------------
# Chave de acesso
# --------------------------------------------------------------------------

def test_chave_real_e_valida():
    assert mod_chave.chave_e_valida(CHAVE_REAL)


def test_chave_real_aceita_formatacao_com_espacos():
    formatada = "5226 0503 0832 3100 4191 6521 7000 0092 2116 7174 2645"
    assert mod_chave.chave_e_valida(formatada)


def test_campos_da_chave_batem_com_o_cupom_impresso():
    dados = mod_chave.interpretar(CHAVE_REAL)
    assert dados.uf == "GO"
    assert dados.ano == 2026 and dados.mes == 5
    assert dados.cnpj_formatado == "03.083.231/0041-91"
    assert dados.e_nfce
    assert dados.serie == "217"
    assert dados.numero == "000009221"


def test_chave_com_digito_trocado_e_rejeitada():
    adulterada = CHAVE_REAL[:43] + ("4" if CHAVE_REAL[43] != "4" else "3")
    assert not mod_chave.chave_e_valida(adulterada)


def test_chave_curta_levanta_erro():
    with pytest.raises(mod_chave.ChaveInvalidaError):
        mod_chave.interpretar("123")


# --------------------------------------------------------------------------
# QR Code
# --------------------------------------------------------------------------

def test_interpreta_url_de_qrcode_em_producao():
    url = (
        "https://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe"
        f"?p={CHAVE_REAL}|2|1|000001|A1B2C3"
    )
    qr = interpretar_url(url)
    assert qr.chave == CHAVE_REAL
    assert qr.uf == "GO"
    assert qr.e_producao
    assert not qr.em_contingencia


def test_qrcode_em_contingencia_e_reconhecido():
    url = (
        "https://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe"
        f"?p={CHAVE_REAL}|2|1|15|365.31|abc|000001|A1B2C3"
    )
    assert interpretar_url(url).em_contingencia


def test_url_sem_parametro_p_e_rejeitada():
    with pytest.raises(QRCodeInvalidoError):
        interpretar_url("https://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe")


# --------------------------------------------------------------------------
# Origem do QR Code
#
# A URL vem de quem envia o cupom. Se qualquer endereço fosse aceito, bastaria
# hospedar um DANFE forjado para injetar preços inventados na base com o selo
# de "conferido na SEFAZ" — o que anularia a própria premissa do projeto.
# --------------------------------------------------------------------------

def test_qrcode_apontando_para_dominio_qualquer_e_rejeitado():
    url = f"https://sefaz-goias.exemplo.com/nfeweb/sites/nfce/danfeNFCe?p={CHAVE_REAL}|2|1"
    with pytest.raises(QRCodeInvalidoError, match="não é o portal da SEFAZ"):
        interpretar_url(url)


def test_dominio_que_apenas_termina_parecido_e_rejeitado():
    """nfeweb.sefaz.go.gov.br.exemplo.com pertence a exemplo.com, não à SEFAZ."""
    url = f"https://nfeweb.sefaz.go.gov.br.exemplo.com/?p={CHAVE_REAL}|2|1"
    with pytest.raises(QRCodeInvalidoError, match="não é o portal da SEFAZ"):
        interpretar_url(url)


def test_mesmo_dominio_em_http_e_rejeitado():
    """Rebaixar para HTTP permitiria interceptar a consulta no caminho."""
    url = f"http://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe?p={CHAVE_REAL}|2|1"
    with pytest.raises(QRCodeInvalidoError, match="não é o portal da SEFAZ"):
        interpretar_url(url)


def test_portal_de_homologacao_continua_aceito():
    url = (
        "https://nfewebhomolog.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe"
        f"?p={CHAVE_REAL}|2|2"
    )
    assert interpretar_url(url).chave == CHAVE_REAL


def test_portal_legado_http_continua_aceito():
    """
    Os QR Codes impressos apontam para o portal legado nfe.sefaz.go.gov.br,
    que segue no ar e só atende por HTTP. Ele é oficial da SEFAZ-GO, então
    precisa ser aceito — do contrário nenhum cupom real de Goiás é lido.
    """
    url = (
        "http://nfe.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe"
        f"?p={CHAVE_REAL}|2|1"
    )
    assert interpretar_url(url).chave == CHAVE_REAL


def test_consulta_recusa_origem_nao_oficial_sem_tocar_na_rede(monkeypatch):
    """A trava precisa agir antes da requisição, não depois."""
    import requests

    def nao_deveria_chamar(*args, **kwargs):
        raise AssertionError("a consulta não pode sair para a rede")

    monkeypatch.setattr(requests, "Session", nao_deveria_chamar)

    url = f"https://servidor-do-atacante.exemplo/?p={CHAVE_REAL}|2|1"
    with pytest.raises(sefaz.ConsultaSEFAZError, match="não é o portal da SEFAZ"):
        sefaz.consultar_por_qrcode(url, CHAVE_REAL)


# --------------------------------------------------------------------------
# Chave de assinatura do cupom
#
# A rota /confirmar grava o que vier dentro do token assinado, sem reconsultar
# a SEFAZ. Uma chave fixa e publicada junto do código deixaria qualquer pessoa
# forjar um cupom e gravá-lo sem passar por um QR Code.
# --------------------------------------------------------------------------

def _limpar_hospedagem(monkeypatch):
    import app as aplicacao

    for nome in aplicacao.MARCAS_DE_HOSPEDAGEM:
        monkeypatch.delenv(nome, raising=False)
    return aplicacao


def test_chave_do_ambiente_e_usada_como_esta(monkeypatch):
    aplicacao = _limpar_hospedagem(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", "chave-vinda-do-painel")
    assert aplicacao._chave_secreta() == "chave-vinda-do-painel"


def test_publicado_sem_chave_o_app_se_recusa_a_subir(monkeypatch):
    aplicacao = _limpar_hospedagem(monkeypatch)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        aplicacao._chave_secreta()


def test_fora_de_hospedagem_sorteia_chave_diferente_a_cada_execucao(monkeypatch):
    aplicacao = _limpar_hospedagem(monkeypatch)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    primeira = aplicacao._chave_secreta()
    segunda = aplicacao._chave_secreta()

    assert primeira != segunda
    assert len(primeira) >= 32
    assert "tabao-desenvolvimento" not in (primeira, segunda)


# --------------------------------------------------------------------------
# Extração da página da SEFAZ
# --------------------------------------------------------------------------

@pytest.fixture
def cupom():
    return sefaz.extrair(FIXTURE.read_text(encoding="utf-8"), chave=CHAVE_REAL)


def test_extrai_os_treze_itens_do_cupom(cupom):
    assert len(cupom.itens) == 13


def test_total_extraido_bate_com_o_impresso(cupom):
    # O cupom impresso traz "Valor a Pagar R$ 365,31".
    assert cupom.total_calculado == pytest.approx(365.31, abs=0.02)


def test_extrai_estabelecimento(cupom):
    assert cupom.estabelecimento.cnpj == "03083231004191"
    assert "CEMA" in cupom.estabelecimento.nome


def test_extrai_item_com_quantidade_fracionada(cupom):
    tomate = next(i for i in cupom.itens if "TOMATE" in i.descricao)
    assert tomate.quantidade == pytest.approx(2.370)
    assert tomate.valor_total == pytest.approx(28.18)
    assert tomate.preco_por_unidade == pytest.approx(11.89, abs=0.01)


def test_html_vazio_levanta_erro():
    with pytest.raises(sefaz.ConsultaSEFAZError):
        sefaz.extrair("")


def test_pagina_sem_itens_levanta_erro():
    with pytest.raises(sefaz.ConsultaSEFAZError):
        sefaz.extrair("<html><body><p>Sessão expirada</p></body></html>")


# --------------------------------------------------------------------------
# Normalização e classificação
# --------------------------------------------------------------------------

def test_normalizar_remove_acento_e_padroniza():
    assert prod.normalizar("Açúcar Cristal 1kg") == "ACUCAR CRISTAL 1KG"


@pytest.mark.parametrize("descricao,esperado", [
    ("ARROZ TP1 TIO JOAO 5KG", "arroz"),
    ("FEIJAO CARIOCA KICALDO 1KG", "feijao"),
    ("TOMATE ANDREA kg", "tomate"),
    ("ACUCAR CRISTAL UNIAO 1KG", "acucar"),
    ("OLEO DE SOJA LIZA 900ML", "oleo"),
])
def test_classifica_itens_da_cesta(descricao, esperado):
    assert prod.classificar(descricao).item == esperado


@pytest.mark.parametrize("descricao", [
    # Casos reais tirados do cupom da CEMA: nenhum pertence à cesta básica.
    "MEIO ASA FGO RESF kg",
    "COXA S COXA FGO CONG QUALITTI kg",
    "LING CHUAR FGO SUP FGO 800G QUEIJO",
    "KETCHUP HEMMER FR 320G TRAD",
    "CARVAO VEGETAL FIAT LUX PC 4kg",
    "MANDIOCA CONG SO MANDIOCA PC 800G VACUO",
    # Armadilhas clássicas de normalização.
    "LEITE DE COCO SOCOCO 200ML",
    "BATATA PALHA ELMA CHIPS 140G",
    "EXTRATO DE TOMATE QUERO 340G",
    "FARINHA DE MANDIOCA TORRADA 1KG",
])
def test_nao_classifica_o_que_nao_e_da_cesta(descricao):
    assert prod.classificar(descricao).item is None


def test_batata_pre_frita_nao_conta_como_batata():
    # Descrição exata da página da SEFAZ: "CONG" = congelada, R$ 25,99 por 2 kg.
    assert prod.classificar("BATATA CONG UAI BATATA PC 2kg TRAD").item is None


def test_batata_in_natura_continua_na_cesta():
    assert prod.classificar("BATATA INGLESA LAVADA KG").item == "batata"


def test_extrai_tamanho_da_embalagem():
    assert prod.extrair_embalagem("ARROZ TP1 5KG") == (5.0, "kg")
    assert prod.extrair_embalagem("OLEO LIZA 900ML") == (0.9, "L")
    assert prod.extrair_embalagem("TOMATE ANDREA kg") is None


def test_preco_por_quilo_torna_embalagens_comparaveis():
    pacote_grande = prod.preco_por_unidade_padrao("ARROZ TP1 5KG", 25.00)
    pacote_pequeno = prod.preco_por_unidade_padrao("ARROZ TP1 1KG", 6.00)
    assert pacote_grande == pytest.approx(5.00)
    assert pacote_pequeno == pytest.approx(6.00)
    assert pacote_grande < pacote_pequeno


# --------------------------------------------------------------------------
# Classificação: casos reais da base em produção
#
# Descrições exatas coletadas em produção (rede VMS Supermercados e outras,
# diferentes da rede do cupom de teste). Antes da correção de fronteira de
# palavra, todas as cinco primeiras eram classificadas erradas e infladas o
# custo da cesta publicado no app.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("descricao", [
    "PIPOCA MICROONDAS SINHA 90GR MANTEIGA CINE",  # sabor manteiga, é pipoca
    "PAO ALH CUISI 300g UN",                       # pão de alho, não francês
    "PAO ALHO ZINHO 300 UN",
    "OLEO ESSEN CIT 120ML",                        # óleo essencial, não de soja
    "OLEO ESSEN EUC 120ML",
    "NESCAFE DOLCE GUSTO MOCHA 216GR",             # CAFE no meio de NESCAFE
    "CAFE COM LEITE GRAO",                         # café com leite, não leite
    "MAC ARROZ ESPAGUETE",                         # macarrão, não arroz
    "PAO DE QJO FORNEART TRAD 400G",               # pão de queijo
    "PAO DE FORMA TRADICI",                        # pão de forma
])
def test_nao_confunde_sabor_e_qualificador_com_produto(descricao):
    assert prod.classificar(descricao).item is None


@pytest.mark.parametrize("descricao,esperado", [
    # Abreviações que o cupom fiscal grava e que antes ficavam invisíveis.
    ("MANT S SAL CARREFOUR", "manteiga"),
    ("FEIJ CAR KICALDO 1kg", "feijao"),
    ("ARR TIO JORGE T1 5kg", "arroz"),
    ("ACUC UNIAO REFINADO", "acucar"),
])
def test_reconhece_abreviacoes_reais_do_cupom(descricao, esperado):
    assert prod.classificar(descricao).item == esperado


def test_abreviacao_curta_so_vale_como_palavra_inteira():
    # "MANT" é manteiga, mas "MANTA" (corte de bacon) não pode virar manteiga.
    assert prod.classificar("MANT S SAL").item == "manteiga"
    assert prod.classificar("BACON MANTA AURORA PED kg").item is None


def test_chave_mais_a_esquerda_vence():
    # "PAO LEITE": as duas chaves aparecem, mas a cabeça é pão.
    assert prod.classificar("PAO LEITE SEVEN BOYS").item == "pao"


def test_codigo_de_oferta_nao_e_lido_como_peso():
    # "OF3" é código de oferta; sem a correção, virava embalagem de 3 kg e o
    # preço do tomate saía dividido por três.
    assert prod.extrair_embalagem("TOMATE SALADET OF3 KG") is None
    # Pesos de verdade continuam sendo lidos.
    assert prod.extrair_embalagem("ARROZ CRISTAL 5KG") == (5.0, "kg")
    assert prod.extrair_embalagem("MANDIOCA PC 800G VACUO") == (0.8, "kg")


# --------------------------------------------------------------------------
# Unidade de medida
#
# O HTML de alguns emissores (Atacadão Costa, cupom real) traz a unidade com um
# número colado — "KG1", "UN1" — que aparecia grudado na tela.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("bruto,esperado", [
    ("KG1", "KG"),
    ("UN1", "UN"),
    ("KG", "KG"),
    ("UN", "UN"),
    ("VD", "VD"),
    ("UN: KG", "KG"),      # rótulo colado
    ("UN: KG1", "KG"),     # rótulo e código, juntos
    ("", "UN"),            # vazio assume unidade
])
def test_normaliza_unidade_sem_lixo(bruto, esperado):
    assert sefaz._normalizar_unidade(bruto) == esperado


def test_extracao_do_cupom_real_nao_traz_unidade_com_numero():
    cupom = sefaz.extrair(FIXTURE_REAL.read_text(encoding="utf-8"), chave=CHAVE_REAL)
    assert all(not u.unidade[-1:].isdigit() for u in cupom.itens)


@pytest.mark.parametrize("valor,esperado", [
    (1, "1"),            # uma unidade não pode virar "1,000" (mil)
    (4, "4"),
    (1.406, "1,406"),    # peso em quilos, vírgula decimal
    (0.988, "0,988"),
    (1.036, "1,036"),
])
def test_quantidade_no_formato_brasileiro(valor, esperado):
    import app
    assert app.filtro_qtd(valor) == esperado


# --------------------------------------------------------------------------
# Busca de produto
# --------------------------------------------------------------------------

def _repo_com(descricoes, tmp_path):
    """Repositório em memória com uma observação por descrição, já classificada."""
    repo = Repositorio(tmp_path / "vazio.json")
    for i, d in enumerate(descricoes):
        repo._precos.append(PrecoObservado(
            descricao_original=d, cnpj=f"{i:014d}", nome_estabelecimento="Loja",
            preco=9.9, unidade="un", observado_em=datetime(2026, 9, 1),
            chave_cupom=f"k{i}", item_cesta=prod.classificar(d).item,
        ))
    return repo


def test_busca_por_item_da_cesta_ignora_intrusos(tmp_path):
    repo = _repo_com([
        "LEITE UHT ITALAC INT 1L",
        "PAO LEITE SEVEN BOYS",       # pão de leite: não pode entrar
        "CAFE COM LEITE GRAO",        # café: não pode entrar
    ], tmp_path)
    achados = {p.descricao_original for p in repo.buscar_produto("leite")}
    assert achados == {"LEITE UHT ITALAC INT 1L"}


def test_busca_livre_respeita_limite_de_palavra(tmp_path):
    repo = _repo_com([
        "CAFE MOINHO FINO EXTRA FORTE 250G",
        "NESCAFE DOLCE GUSTO MOCHA 216GR",   # CAFE no meio: não pode entrar
    ], tmp_path)
    achados = {p.descricao_original for p in repo.buscar_produto("cafe")}
    assert achados == {"CAFE MOINHO FINO EXTRA FORTE 250G"}


# --------------------------------------------------------------------------
# Estatística
# --------------------------------------------------------------------------

def test_medidas_de_posicao():
    valores = [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]
    assert est.media(valores) == pytest.approx(5.0)
    assert est.mediana(valores) == pytest.approx(4.5)
    assert est.desvio_padrao(valores) == pytest.approx(2.1381, abs=1e-3)


def test_mediana_com_numero_impar_de_valores():
    assert est.mediana([3.0, 1.0, 2.0]) == 2.0


def test_quartis():
    q1, q2, q3 = est.quartis([1, 2, 3, 4, 5])
    assert (q1, q2, q3) == (2.0, 3.0, 4.0)


def test_detecta_preco_absurdo_como_atipico():
    # Preços de tomate plausíveis, mais um erro grosseiro.
    precos = [8.90, 9.50, 9.90, 10.20, 8.75, 9.10, 119.00]
    assert est.e_atipico(119.00, precos)
    assert not est.e_atipico(9.50, precos)


def test_remover_atipicos_preserva_os_normais():
    precos = [8.90, 9.50, 9.90, 10.20, 8.75, 119.00]
    limpos = est.remover_atipicos(precos)
    assert 119.00 not in limpos
    assert len(limpos) == 5


def test_poucos_dados_nao_geram_falso_atipico():
    assert not est.e_atipico(50.0, [10.0, 11.0])


def test_confianca_sobe_com_confirmacoes():
    sozinho = est.confianca_bayesiana(0, 0)
    confirmado = est.confianca_bayesiana(3, 0)
    contestado = est.confianca_bayesiana(0, 3)
    assert confirmado > sozinho > contestado


def test_confianca_cai_com_o_tempo():
    assert est.penalidade_por_idade(0) == 1.0
    assert est.penalidade_por_idade(7) == pytest.approx(0.5)
    assert est.confianca_final(2, 0, 14) < est.confianca_final(2, 0, 0)


# --------------------------------------------------------------------------
# Fila, repositório e ranking
# --------------------------------------------------------------------------

def test_fila_e_fifo_e_deduplica():
    fila = FilaProcessamento()
    assert fila.enfileirar("url1", "chave1")
    assert fila.enfileirar("url2", "chave2")
    assert not fila.enfileirar("url1", "chave1")  # já está na fila
    assert len(fila) == 2
    assert fila.desenfileirar().chave == "chave1"
    assert fila.desenfileirar().chave == "chave2"
    assert fila.vazia()


def _preco(item, cnpj, nome, valor, dias_atras=0):
    return PrecoObservado(
        item_cesta=item, descricao_original=item.upper(), cnpj=cnpj,
        nome_estabelecimento=nome, preco=valor, unidade="kg",
        observado_em=datetime.now() - timedelta(days=dias_atras),
        chave_cupom=f"{cnpj}-{item}",
    )


def test_repositorio_grava_e_recarrega(tmp_path, cupom):
    caminho = tmp_path / "precos.json"
    repo = Repositorio(caminho)
    gravados = repo.registrar_cupom(cupom)
    repo.salvar()

    # Todos os itens do cupom entram na base; só o tomate é da cesta básica.
    assert gravados == len(cupom.itens)
    recarregado = Repositorio(caminho)
    assert len(recarregado) == len(cupom.itens)
    assert recarregado.itens_cobertos() == {"tomate"}


def test_repositorio_ignora_cupom_repetido(tmp_path, cupom):
    repo = Repositorio(tmp_path / "precos.json")
    assert repo.registrar_cupom(cupom) == len(cupom.itens)
    assert repo.registrar_cupom(cupom) == 0


def test_matriz_produto_por_estabelecimento():
    precos = [
        _preco("arroz", "1", "Mercado A", 6.00),
        _preco("arroz", "2", "Mercado B", 7.50),
        _preco("feijao", "1", "Mercado A", 8.00),
    ]
    matriz = matriz_precos(precos)
    assert matriz["arroz"]["1"] == 6.00
    assert matriz["arroz"]["2"] == 7.50
    assert "2" not in matriz["feijao"]


def test_matriz_mantem_observacao_mais_recente():
    precos = [
        _preco("arroz", "1", "Mercado A", 6.00, dias_atras=10),
        _preco("arroz", "1", "Mercado A", 7.00, dias_atras=1),
    ]
    assert matriz_precos(precos)["arroz"]["1"] == 7.00


def test_ranking_ordena_do_mais_barato_ao_mais_caro():
    itens = ["arroz", "feijao", "acucar", "oleo", "leite", "cafe", "tomate"]
    precos = []
    for item in itens:
        precos.append(_preco(item, "1", "Mercado Barato", 5.00))
        precos.append(_preco(item, "2", "Mercado Caro", 10.00))

    ranking = montar_ranking(precos, cobertura_minima=0.5)
    assert ranking.mais_barato.nome == "Mercado Barato"
    assert ranking.mais_caro.nome == "Mercado Caro"
    assert ranking.economia_possivel > 0


def test_ranking_exclui_mercado_com_cobertura_baixa():
    precos = [
        _preco(i, "1", "Completo", 5.00)
        for i in ["arroz", "feijao", "acucar", "oleo", "leite", "cafe", "tomate"]
    ]
    precos.append(_preco("arroz", "2", "So Arroz", 1.00))

    ranking = montar_ranking(precos, cobertura_minima=0.5)
    nomes = [e.nome for e in ranking.estabelecimentos]
    assert "Completo" in nomes
    assert "So Arroz" not in nomes  # seria "o mais barato" sem ter a cesta


def test_dias_desde_atualizacao_com_data_com_fuso():
    # O Postgres devolve observado_em com fuso (timestamptz); subtrair de um
    # datetime.now() ingênuo levantava TypeError e derrubava a página de preços.
    from tabao.modelos import PrecoObservado

    com_fuso = datetime.now().astimezone() - timedelta(days=3)
    precos = [
        PrecoObservado(descricao_original=i.upper(), cnpj="1", nome_estabelecimento="Loja",
                       preco=5.0, unidade="kg", observado_em=com_fuso,
                       chave_cupom="k" + i, item_cesta=i)
        for i in ["arroz", "feijao", "acucar", "oleo", "leite", "cafe", "tomate"]
    ]
    ranking = montar_ranking(precos, cobertura_minima=0.5)
    assert ranking.mais_barato.dias_desde_atualizacao == 3


# --------------------------------------------------------------------------
# Página real da SEFAZ-GO
# --------------------------------------------------------------------------

@pytest.fixture
def cupom_real():
    """Cupom extraído da página que a SEFAZ realmente devolveu."""
    return sefaz.extrair(FIXTURE_REAL.read_text(encoding="utf-8"), chave=CHAVE_REAL)


def test_pagina_real_tem_dezessete_itens(cupom_real):
    # A foto do cupom estava dobrada e mostrava 13 linhas; a nota tem 17.
    assert len(cupom_real.itens) == 17


def test_total_da_pagina_real_bate_exatamente(cupom_real):
    assert cupom_real.total_calculado == pytest.approx(365.31, abs=0.01)


def test_estabelecimento_da_pagina_real(cupom_real):
    assert cupom_real.estabelecimento.cnpj == "03083231004191"
    assert "CEMA CENTRAL MINEIRA" in cupom_real.estabelecimento.nome


def test_desembrulha_envelope_map_da_sefaz():
    html = sefaz.desembrulhar_resposta(ENVELOPE_REAL.read_text(encoding="utf-8"))
    assert "tabResult" in html
    assert "AZEITONA" in html


def test_envelope_com_erro_levanta_excecao():
    xml = "<Map><STATUS>ERROR</STATUS><MESSAGE>Nota nao encontrada</MESSAGE></Map>"
    with pytest.raises(sefaz.ConsultaSEFAZError):
        sefaz.desembrulhar_resposta(xml)


def test_batata_congelada_da_pagina_real_nao_entra_na_cesta(cupom_real):
    # Achado real: "BATATA CONG UAI BATATA PC 2kg" é pré-frita congelada.
    batata = next(i for i in cupom_real.itens if "BATATA" in i.descricao)
    assert prod.classificar(batata.descricao).item is None


def test_tomate_da_pagina_real_entra_na_cesta(cupom_real):
    tomates = [i for i in cupom_real.itens if "TOMATE" in i.descricao]
    assert len(tomates) == 2  # duas pesagens na mesma compra
    assert all(prod.classificar(i.descricao).item == "tomate" for i in tomates)


# --------------------------------------------------------------------------
# Categorias: todos os produtos, não só a cesta
# --------------------------------------------------------------------------

@pytest.mark.parametrize("descricao,esperado", [
    ("TOMATE ANDREA kg", "hortifruti"),
    ("BACON MANTA AURORA PED kg", "carnes"),
    ("QUEIJO MUSS VIDALAC PED kg", "laticinios"),
    ("KETCHUP HEMMER FR 320G TRAD", "mercearia"),
    ("CARVAO VEGETAL FIAT LUX PC 4kg", "casa"),
    ("MEIO ASA FGO RESF kg", "carnes"),
])
def test_categoriza_produtos_do_cupom_real(descricao, esperado):
    assert cat.categorizar(descricao) == esperado


def test_produto_desconhecido_cai_em_outros():
    assert cat.categorizar("XYZ PRODUTO INEXISTENTE 123") == "outros"


def test_repositorio_grava_todos_os_itens(tmp_path, cupom_real):
    repo = Repositorio(tmp_path / "precos.json")
    gravados = repo.registrar_cupom(cupom_real)

    # Todos os 17 itens entram na base, não apenas os 2 da cesta.
    assert gravados == 17
    assert len(repo.precos_da_cesta) == 2
    assert repo.itens_cobertos() == {"tomate"}
    assert "carnes" in repo.categorias_cobertas()


def test_busca_livre_de_produto(tmp_path, cupom_real):
    repo = Repositorio(tmp_path / "precos.json")
    repo.registrar_cupom(cupom_real)
    assert len(repo.buscar_produto("bacon")) == 1
    assert len(repo.buscar_produto("tomate")) == 2
    assert repo.buscar_produto("inexistente") == []


def test_ranking_ignora_itens_fora_da_cesta(tmp_path, cupom_real):
    """Produtos fora da cesta não podem inflar o custo do indicador oficial."""
    repo = Repositorio(tmp_path / "precos.json")
    repo.registrar_cupom(cupom_real)
    custos = montar_ranking(repo.precos, cobertura_minima=0.0).estabelecimentos
    assert len(custos) == 1
    # Só o tomate foi classificado; o custo deve refletir apenas ele.
    assert set(custos[0].detalhe) == {"tomate"}


def test_mad_zero_nao_descarta_preco_plausivel():
    """
    Regressão: quando a maioria dos preços é idêntica o MAD vira zero.

    Antes da correção, qualquer valor diferente virava "infinitamente atípico"
    e o mercado mais barato sumia do ranking.
    """
    precos = [8.90, 9.90, 11.89, 11.89, 11.89]
    assert not est.e_atipico(8.90, precos)
    assert not est.e_atipico(9.90, precos)


def test_mad_quase_zero_nao_descarta_preco_plausivel():
    """
    Regressão do caso real: preços quase idênticos por arredondamento.

    Tomate a 11,8889 / 11,89 / 11,8917 (mesmo preço por quilo, quantidades
    diferentes) deixava o MAD em 0,001. O tomate de R$ 8,90 do mercado mais
    barato era descartado com z = -720 e sumia do ranking.
    """
    precos = [8.90, 9.90, 11.8889, 11.89, 11.8917]
    assert not est.e_atipico(8.90, precos)
    assert abs(est.escore_z_robusto(8.90, precos)) < 3.5


def test_ranking_mantem_o_mercado_mais_barato_com_precos_repetidos():
    """O mercado mais barato não pode perder um item por causa do MAD."""
    from datetime import datetime as _dt
    itens = ["arroz", "feijao", "acucar", "oleo", "leite", "cafe", "tomate"]
    precos = []
    for item in itens:
        precos.append(_preco(item, "1", "Barato", 5.00))
        precos.append(_preco(item, "2", "Medio", 9.00))
        precos.append(_preco(item, "3", "Caro", 9.00))
        precos.append(_preco(item, "4", "Caro2", 9.00))

    ranking = montar_ranking(precos, cobertura_minima=0.5)
    barato = next(e for e in ranking.estabelecimentos if e.nome == "Barato")
    assert barato.itens_encontrados == len(itens)


def test_mad_zero_ainda_detecta_absurdo():
    assert est.e_atipico(200.0, [11.89, 11.89, 11.89, 12.00])


def test_valores_todos_identicos_sinalizam_diferente():
    assert est.e_atipico(9.00, [10.0, 10.0, 10.0])
    assert not est.e_atipico(10.0, [10.0, 10.0, 10.0])


# --------------------------------------------------------------------------
# Fluxo sem estado (necessário em hospedagem serverless)
# --------------------------------------------------------------------------

def test_cupom_sobrevive_a_ida_e_volta_em_dicionario(cupom_real):
    """O cupom precisa ser serializável para viajar no formulário."""
    from tabao.modelos import Cupom

    volta = Cupom.de_dicionario(cupom_real.para_dicionario())
    assert len(volta.itens) == len(cupom_real.itens)
    assert volta.total_calculado == cupom_real.total_calculado
    assert volta.estabelecimento.cnpj == cupom_real.estabelecimento.cnpj
    assert volta.emitido_em == cupom_real.emitido_em


def test_token_assinado_devolve_o_mesmo_cupom(cupom_real):
    import app as aplicacao

    token = aplicacao.empacotar_cupom(cupom_real)
    volta = aplicacao.desempacotar_cupom(token)
    assert volta is not None
    assert volta.chave == cupom_real.chave
    assert len(volta.itens) == len(cupom_real.itens)


def test_token_adulterado_e_recusado(cupom_real):
    """
    Sem a assinatura, alguém poderia editar os preços entre a conferência e a
    confirmação e envenenar a base colaborativa.
    """
    import app as aplicacao

    token = aplicacao.empacotar_cupom(cupom_real)
    assert aplicacao.desempacotar_cupom(token[:-6] + "AAAAAA") is None
    assert aplicacao.desempacotar_cupom("qualquer-coisa") is None
    assert aplicacao.desempacotar_cupom("") is None


def test_mapa_usa_os_mercados_embarcados(tmp_path):
    """
    Em produção o disco é efêmero: sem o arquivo versionado, o mapa nasceria
    vazio e o app voltaria a pedir a cidade.
    """
    from tabao.mapa import CacheMapa

    cache = CacheMapa(tmp_path / "nao-existe.json")
    assert len(cache.locais) > 100
    assert cache.area == "Goiânia"
    assert cache.centro is not None


# --------------------------------------------------------------------------
# Robustez: falhas externas, dados corrompidos e erros inesperados
# --------------------------------------------------------------------------

class _RespostaFalsa:
    def __init__(self, status, texto=""):
        self.status_code = status
        self.text = texto
        self.encoding = None


class _ClienteFalso:
    """Devolve, em ordem, respostas ou exceções pré-programadas."""

    def __init__(self, *roteiro):
        self.roteiro = list(roteiro)
        self.chamadas = 0

    def get(self, url, **kwargs):
        self.chamadas += 1
        proximo = self.roteiro.pop(0)
        if isinstance(proximo, Exception):
            raise proximo
        return proximo


@pytest.fixture
def sem_pausa(monkeypatch):
    monkeypatch.setattr(sefaz, "PAUSA_ENTRE_TENTATIVAS", 0)


def test_retentativa_recupera_queda_de_conexao(sem_pausa):
    cliente = _ClienteFalso(ConnectionError("caiu"), _RespostaFalsa(200))
    assert sefaz._get_com_retentativa(cliente, "u").status_code == 200
    assert cliente.chamadas == 2


def test_retentativa_recupera_erro_5xx(sem_pausa):
    cliente = _ClienteFalso(_RespostaFalsa(503), _RespostaFalsa(200))
    assert sefaz._get_com_retentativa(cliente, "u").status_code == 200


def test_retentativa_nao_repete_erro_4xx(sem_pausa):
    cliente = _ClienteFalso(_RespostaFalsa(404))
    assert sefaz._get_com_retentativa(cliente, "u").status_code == 404
    assert cliente.chamadas == 1


def test_retentativa_desiste_e_propaga_a_falha(sem_pausa):
    cliente = _ClienteFalso(ConnectionError("1"), ConnectionError("2"))
    with pytest.raises(ConnectionError):
        sefaz._get_com_retentativa(cliente, "u")


def test_base_json_corrompida_e_guardada_e_nao_sobrescrita(tmp_path):
    base = tmp_path / "precos.json"
    base.write_text("{ isto não é json", encoding="utf-8")

    repo = Repositorio(base)
    assert len(repo) == 0
    guardados = list(tmp_path.glob("precos.json.corrompido-*"))
    assert len(guardados) == 1
    assert guardados[0].read_text(encoding="utf-8") == "{ isto não é json"

    repo.salvar()
    assert guardados[0].exists()


def test_salvar_nao_deixa_temporario(tmp_path, cupom_real):
    repo = Repositorio(tmp_path / "precos.json")
    repo.registrar_cupom(cupom_real)
    repo.salvar()
    assert [p.name for p in tmp_path.iterdir()] == ["precos.json"]
    assert len(Repositorio(tmp_path / "precos.json")) == len(cupom_real.itens)


def test_postgres_trata_corrida_de_cupom_duplicado(cupom_real):
    from tabao.banco import RepositorioPostgres

    class Duplicado(Exception):
        sqlstate = "23505"

    repo = RepositorioPostgres.__new__(RepositorioPostgres)
    repo.ja_processado = lambda chave: False

    def gravar(_cupom):
        raise Duplicado()

    repo._gravar_cupom = gravar
    assert repo.registrar_cupom(cupom_real) == 0


@pytest.fixture
def cliente_web(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import app as modulo_app

    monkeypatch.setattr(modulo_app, "BASE", tmp_path / "precos.json")
    # Testes não saem para a internet: localizar mercado vira "não achou".
    monkeypatch.setattr(modulo_app, "localizar_estabelecimento", lambda *a, **k: False)
    modulo_app.app.config["TESTING"] = False
    modulo_app.app.config["PROPAGATE_EXCEPTIONS"] = False
    return modulo_app


def test_banco_fora_do_ar_mostra_pagina_503(cliente_web, monkeypatch):
    from tabao.banco import BancoError

    def falha(_caminho):
        raise BancoError("sem conexão")

    monkeypatch.setattr(cliente_web, "criar_repositorio", falha)
    resposta = cliente_web.app.test_client().get("/precos")
    assert resposta.status_code == 503
    assert "indisponível" in resposta.get_data(as_text=True)


def test_erro_inesperado_mostra_pagina_amigavel(cliente_web, monkeypatch):
    def falha(_caminho):
        raise KeyError("bug")

    monkeypatch.setattr(cliente_web, "criar_repositorio", falha)
    resposta = cliente_web.app.test_client().get("/precos")
    assert resposta.status_code == 500
    assert "Algo deu errado" in resposta.get_data(as_text=True)


def test_repositorio_e_fechado_ao_fim_da_requisicao(cliente_web, monkeypatch):
    fechados = []

    class RepoFalso(Repositorio):
        def fechar(self):
            fechados.append(True)

    monkeypatch.setattr(cliente_web, "criar_repositorio", RepoFalso)
    cliente_web.app.test_client().get("/precos")
    assert fechados == [True]


def test_layout_inesperado_da_sefaz_vira_mensagem(monkeypatch, sem_pausa):
    import requests

    class SessaoFalsa:
        headers = {}

        def get(self, url, **kwargs):
            return _RespostaFalsa(200, "<Map/>")

    monkeypatch.setattr(requests, "Session", SessaoFalsa)
    monkeypatch.setattr(sefaz, "desembrulhar_resposta",
                        lambda _x: (_ for _ in ()).throw(AttributeError("x")))
    url = ("https://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe?p="
           f"{CHAVE_REAL}|2|1|1|ABC")
    with pytest.raises(sefaz.ConsultaSEFAZError, match="layout"):
        sefaz.consultar_por_qrcode(url, CHAVE_REAL)


def test_pagina_inexistente_tem_404_amigavel(cliente_web):
    resposta = cliente_web.app.test_client().get("/nao-existe")
    assert resposta.status_code == 404
    assert "não encontrada" in resposta.get_data(as_text=True)


def test_esquema_do_postgres_e_criado_uma_vez_por_processo(monkeypatch):
    from tabao import banco

    criacoes = []

    class RepoFalso:
        def __init__(self, url):
            pass

        def criar_esquema(self):
            criacoes.append(True)

    monkeypatch.setenv("DATABASE_URL", "postgresql://falso")
    monkeypatch.setattr(banco, "RepositorioPostgres", RepoFalso)
    monkeypatch.setattr(banco, "_esquema_garantido", False)

    banco.criar_repositorio()
    banco.criar_repositorio()
    assert criacoes == [True]


# --------------------------------------------------------------------------
# Validação do cupom, limite de envios e prazo da consulta
# --------------------------------------------------------------------------

from tabao.limite import LimitadorDeTaxa
from tabao.validacao import CupomInvalidoError, problemas_do_cupom, validar_cupom


def test_cupom_real_passa_na_validacao(cupom_real):
    assert problemas_do_cupom(cupom_real) == []


def test_validacao_recusa_preco_zerado(cupom_real):
    cupom_real.itens[0].valor_total = 0
    with pytest.raises(CupomInvalidoError, match="zerado"):
        validar_cupom(cupom_real)


def test_validacao_recusa_quantidade_absurda(cupom_real):
    cupom_real.itens[0].quantidade = 50_000
    assert any("quantidade" in p for p in problemas_do_cupom(cupom_real))


def test_validacao_recusa_data_no_futuro(cupom_real):
    agora = cupom_real.emitido_em.replace(tzinfo=None) - timedelta(days=10)
    cupom_real.emitido_em = cupom_real.emitido_em.replace(tzinfo=None)
    assert any("futuro" in p for p in problemas_do_cupom(cupom_real, agora))


def test_validacao_recusa_total_que_nao_bate(cupom_real):
    cupom_real.valor_total = cupom_real.total_calculado + 100
    assert any("soma" in p for p in problemas_do_cupom(cupom_real))


def test_validacao_recusa_linha_incoerente(cupom_real):
    item = cupom_real.itens[0]
    item.valor_total = item.quantidade * item.valor_unitario * 3
    assert any("não bate" in p for p in problemas_do_cupom(cupom_real))


def test_limitador_barra_rajada_e_libera_depois_da_janela():
    limite = LimitadorDeTaxa(limite=2, janela=60)
    assert limite.permitir("ip", agora=0)
    assert limite.permitir("ip", agora=1)
    assert not limite.permitir("ip", agora=2)
    assert limite.permitir("outro-ip", agora=2)
    assert limite.permitir("ip", agora=61)


def test_prazo_esgotado_nao_faz_nova_requisicao(sem_pausa):
    import time

    cliente = _ClienteFalso(_RespostaFalsa(200))
    with pytest.raises(TimeoutError):
        sefaz._get_com_retentativa(cliente, "u", prazo=time.monotonic())
    assert cliente.chamadas == 0


def test_prazo_encolhe_o_timeout_da_requisicao(sem_pausa):
    import time

    recebido = {}

    class Cliente:
        def get(self, url, **kwargs):
            recebido.update(kwargs)
            return _RespostaFalsa(200)

    sefaz._get_com_retentativa(Cliente(), "u", prazo=time.monotonic() + 8, timeout=15)
    assert recebido["timeout"] <= 8


URL_QR_REAL = ("https://nfeweb.sefaz.go.gov.br/nfeweb/sites/nfce/danfeNFCe?p="
               f"{CHAVE_REAL}|2|1|1|ABC")


@pytest.fixture
def web_com_sefaz_falsa(cliente_web, monkeypatch, cupom_real):
    cliente_web.LIMITE_ENVIOS.limpar()
    cliente_web.LIMITE_CONFIRMACOES.limpar()
    monkeypatch.setattr(cliente_web.sefaz, "consultar_por_qrcode",
                        lambda url, chave: cupom_real)
    return cliente_web


def test_fluxo_completo_envio_conferencia_e_gravacao(web_com_sefaz_falsa, cupom_real):
    import re

    cliente = web_com_sefaz_falsa.app.test_client()

    conferencia = cliente.post("/enviar", data={"url": URL_QR_REAL})
    assert conferencia.status_code == 200
    html = conferencia.get_data(as_text=True)
    token = re.search(r'name="cupom" value="([^"]+)"', html).group(1)

    gravacao = cliente.post("/confirmar", data={"cupom": token})
    assert gravacao.status_code == 302

    base = Repositorio(web_com_sefaz_falsa.BASE)
    assert len(base) == len(cupom_real.itens)
    assert base.ja_processado(cupom_real.chave)

    # Reenviar o mesmo cupom não duplica nada.
    de_novo = cliente.post("/enviar", data={"url": URL_QR_REAL})
    assert de_novo.status_code == 302
    assert len(Repositorio(web_com_sefaz_falsa.BASE)) == len(cupom_real.itens)


def test_envio_de_cupom_incoerente_e_recusado(web_com_sefaz_falsa, cupom_real):
    cupom_real.itens[0].valor_total = 0
    resposta = web_com_sefaz_falsa.app.test_client().post("/enviar", data={"url": URL_QR_REAL})
    assert resposta.status_code == 302
    assert not Path(web_com_sefaz_falsa.BASE).exists()


def test_rajada_de_envios_recebe_429(web_com_sefaz_falsa):
    cliente = web_com_sefaz_falsa.app.test_client()
    codigos = [cliente.post("/enviar", data={"url": URL_QR_REAL}).status_code
               for _ in range(11)]
    assert codigos[-1] == 429
    assert 429 not in codigos[:10]


# --------------------------------------------------------------------------
# Desempenho: conexão sob demanda e cache de leitura do Postgres
# --------------------------------------------------------------------------

class _CursorFalso:
    def __init__(self, conexao):
        self.conexao = conexao

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params=None):
        self.conexao.consultas.append(sql)

    def fetchall(self):
        return self.conexao.linhas


class _ConexaoFalsa:
    def __init__(self, linhas):
        self.linhas = linhas
        self.consultas = []

    def cursor(self):
        return _CursorFalso(self)

    def close(self):
        pass


@pytest.fixture
def postgres_falso(monkeypatch):
    from tabao import banco

    banco.limpar_cache()
    agora = datetime(2026, 5, 15, 10, 0)
    linhas = [
        ("ARROZ TIPO 1 5KG", "111", "Mercado A", 25.9, "un", agora, "c1", "graos", "arroz", ""),
        ("SABAO EM PO", "222", "Mercado B", 12.0, "un", agora, "c2", "limpeza", None, ""),
    ]
    conexao = _ConexaoFalsa(linhas)
    conexoes = []

    def conectar(_url):
        conexoes.append(conexao)
        return conexao

    monkeypatch.setattr(banco, "_conectar", conectar)
    yield banco, conexao, conexoes
    banco.limpar_cache()


def test_postgres_nao_conecta_sem_consulta(postgres_falso):
    banco, _, conexoes = postgres_falso
    repo = banco.RepositorioPostgres("postgresql://falso")
    repo.fechar()
    assert conexoes == []


def test_painel_inteiro_faz_uma_unica_consulta(postgres_falso):
    banco, conexao, _ = postgres_falso
    repo = banco.RepositorioPostgres("postgresql://falso")

    assert len(repo) == 2
    assert len(repo.precos_da_cesta) == 1
    assert repo.estabelecimentos() == {"111": "Mercado A", "222": "Mercado B"}
    assert repo.itens_cobertos() == {"arroz"}
    # A categoria vem da descrição, não da coluna gravada ("graos" na linha).
    assert repo.categorias_cobertas() == {"mercearia": 1, "limpeza": 1}
    assert [p.descricao_original for p in repo.buscar_produto("arroz")] == ["ARROZ TIPO 1 5KG"]
    assert len(conexao.consultas) == 1

    # Outra requisição no mesmo processo: servida do cache, sem conexão nova.
    outro = banco.RepositorioPostgres("postgresql://falso")
    assert len(outro.precos) == 2
    assert len(conexao.consultas) == 1


def test_cache_expira(postgres_falso, monkeypatch):
    banco, conexao, _ = postgres_falso
    repo = banco.RepositorioPostgres("postgresql://falso")
    repo.precos
    monkeypatch.setattr(banco, "CACHE_SEGUNDOS", 0)
    repo.precos
    assert len(conexao.consultas) == 2


def test_mapa_mostra_so_mercados_com_precos(cliente_web, monkeypatch, cupom_real):
    import json as _json
    import re

    repo = Repositorio(cliente_web.BASE)
    repo.registrar_cupom(cupom_real)
    mercado = repo.registro_estabelecimentos[cupom_real.estabelecimento.cnpj]
    mercado.latitude, mercado.longitude = -16.65, -49.25
    repo.atualizar_estabelecimento(mercado)
    repo.salvar()

    html = cliente_web.app.test_client().get("/mapa").get_data(as_text=True)
    linha = next(l for l in html.splitlines() if "const LOCAIS = " in l)
    locais = _json.loads(linha.split("const LOCAIS = ", 1)[1].rstrip().rstrip(";"))
    assert locais, "o mercado do cupom deveria aparecer"
    assert all(local["cnpj"] for local in locais)
    assert all("tipo" in local for local in locais)
    assert "#C1440E\"></i>sem preços" not in html


# --------------------------------------------------------------------------
# Comparação justa entre mercados com cestas diferentes
# --------------------------------------------------------------------------

from tabao.cesta import CustoEstabelecimento, cesta_comparavel


def _custo(cnpj, detalhe):
    return CustoEstabelecimento(cnpj=cnpj, nome=cnpj, custo_total=sum(detalhe.values()),
                                itens_encontrados=len(detalhe), detalhe=detalhe)


def test_comparacao_usa_so_itens_em_comum():
    # B parece mais barato no total só porque tem menos itens registrados.
    a = _custo("A", {"arroz": 20, "feijao": 8, "leite": 5, "cafe": 15, "carne": 40})
    b = _custo("B", {"arroz": 22, "feijao": 9, "leite": 6})
    assert b.custo_total < a.custo_total

    comparavel = cesta_comparavel([a, b])
    assert comparavel.metodo == "comum"
    assert comparavel.itens == ["arroz", "feijao", "leite"]
    assert comparavel.custos == {"A": 33, "B": 37}


def test_poucos_itens_em_comum_preenche_pela_mediana():
    a = _custo("A", {"arroz": 20, "feijao": 8})
    b = _custo("B", {"arroz": 22, "leite": 6})
    comparavel = cesta_comparavel([a, b])
    assert comparavel.metodo == "mediana"
    assert comparavel.itens == ["arroz", "feijao", "leite"]
    assert comparavel.custos == {"A": 34, "B": 36}
    assert comparavel.estimados == {"A": 1, "B": 1}


def test_rotas_da_viabilidade_sao_calculadas_em_paralelo(monkeypatch):
    import threading
    import time as _time
    from tabao import rota

    ativos, pico = [0], [0]
    trava = threading.Lock()

    def trajeto_lento(origem, destino, usar_ruas=True, com_desenho=False):
        with trava:
            ativos[0] += 1
            pico[0] = max(pico[0], ativos[0])
        _time.sleep(0.05)
        with trava:
            ativos[0] -= 1
        return rota.trajeto_em_linha_reta(origem, destino)

    monkeypatch.setattr(rota, "calcular_trajeto", trajeto_lento)
    candidatos = [(f"M{i}", str(i), 100.0 + i, (-16.6 - i / 100, -49.2)) for i in range(4)]
    resultado = rota.avaliar((-16.6, -49.2), candidatos)
    assert len(resultado) == 4
    assert pico[0] > 1


# --------------------------------------------------------------------------
# Contas de usuário
# --------------------------------------------------------------------------

from tabao.contas import CONSUMO_MEDIO_KM_L, ContaError, ler_veiculo


def _csrf(cliente, caminho):
    import re
    html = cliente.get(caminho).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture
def web_contas(cliente_web):
    for limite in (cliente_web.LIMITE_LOGIN, cliente_web.LIMITE_CADASTRO):
        limite.limpar()
    return cliente_web


def _cadastrar(cliente, email="ana@exemplo.com", senha="senha-forte-1"):
    return cliente.post("/cadastro", data={
        "csrf": _csrf(cliente, "/cadastro"), "nome": "Ana Souza", "email": email,
        "senha": senha, "confirmacao": senha,
    })


def test_cadastro_login_e_sair(web_contas):
    cliente = web_contas.app.test_client()
    resposta = _cadastrar(cliente)
    assert resposta.status_code == 302 and resposta.location.endswith("/perfil")
    assert "Ana" in cliente.get("/perfil").get_data(as_text=True)

    cliente.post("/sair", data={"csrf": _csrf(cliente, "/perfil")})
    assert cliente.get("/perfil").status_code == 302

    errada = cliente.post("/entrar", data={
        "csrf": _csrf(cliente, "/entrar"), "email": "ana@exemplo.com", "senha": "outra-senha"})
    assert errada.status_code == 401

    certa = cliente.post("/entrar", data={
        "csrf": _csrf(cliente, "/entrar"), "email": "ANA@exemplo.com ", "senha": "senha-forte-1"})
    assert certa.status_code == 302
    assert cliente.get("/perfil").status_code == 200


def test_senha_nao_e_guardada_em_texto(web_contas):
    _cadastrar(web_contas.app.test_client())
    conteudo = Path(web_contas.BASE).read_text(encoding="utf-8")
    assert "senha-forte-1" not in conteudo
    assert "ana@exemplo.com" in conteudo


def test_email_repetido_e_recusado(web_contas):
    _cadastrar(web_contas.app.test_client())
    resposta = _cadastrar(web_contas.app.test_client())
    assert resposta.status_code == 400
    assert "Já existe" in resposta.get_data(as_text=True)


def test_senha_curta_e_recusada(web_contas):
    resposta = _cadastrar(web_contas.app.test_client(), senha="curta")
    assert resposta.status_code == 400


def test_formulario_sem_csrf_e_recusado(web_contas):
    resposta = web_contas.app.test_client().post("/entrar", data={
        "email": "ana@exemplo.com", "senha": "senha-forte-1"})
    assert resposta.status_code == 400


def test_login_nao_redireciona_para_outro_site(web_contas):
    cliente = web_contas.app.test_client()
    _cadastrar(cliente)
    cliente.post("/sair", data={"csrf": _csrf(cliente, "/perfil")})
    resposta = cliente.post("/entrar", data={
        "csrf": _csrf(cliente, "/entrar"), "email": "ana@exemplo.com",
        "senha": "senha-forte-1", "proximo": "//golpe.com/x"})
    assert "golpe.com" not in resposta.location
    assert resposta.location.endswith("/mapa")


def test_rajada_de_senhas_e_barrada(web_contas):
    cliente = web_contas.app.test_client()
    token = _csrf(cliente, "/entrar")
    codigos = [cliente.post("/entrar", data={"csrf": token, "email": "x@y.com",
                                             "senha": "errada-123"}).status_code
               for _ in range(9)]
    assert codigos[-1] == 429


def test_perfil_salva_veiculo_e_nao_sei_usa_media(web_contas):
    cliente = web_contas.app.test_client()
    _cadastrar(cliente)
    cliente.post("/perfil", data={
        "csrf": _csrf(cliente, "/perfil"), "nome": "Ana", "combustivel": "etanol",
        "preco_combustivel": "4,59", "consumo_km_l": "", "nao_sei": "1"})

    usuario = Repositorio(web_contas.BASE).usuario_por_email("ana@exemplo.com")
    assert usuario.preco_combustivel == 4.59
    assert usuario.consumo_km_l is None
    assert usuario.consumo_efetivo == CONSUMO_MEDIO_KM_L["etanol"]

    assert usuario.preferencias(6.0) == {
        "consumo": CONSUMO_MEDIO_KM_L["etanol"], "preco": 4.59,
        "consumo_estimado": True, "combustivel": "etanol"}


def test_ler_veiculo_valida_numeros():
    assert ler_veiculo("gasolina", "6,49", "12,5", False) == {
        "combustivel": "gasolina", "preco_combustivel": 6.49, "consumo_km_l": 12.5}
    with pytest.raises(ContaError):
        ler_veiculo("gasolina", "abc", "", True)
    with pytest.raises(ContaError):
        ler_veiculo("gasolina", "6", "300", False)
    with pytest.raises(ContaError):
        ler_veiculo("diesel-de-foguete", "6", "", True)


def test_tela_de_comparacao_abre_com_e_sem_login(web_contas):
    cliente = web_contas.app.test_client()
    html = cliente.get("/comparar").get_data(as_text=True)
    assert "Onde compensa comprar" in html
    assert "const PERFIL = null" in html

    _cadastrar(cliente)
    html = cliente.get("/comparar").get_data(as_text=True)
    assert '"consumo_estimado": true' in html


def test_cartao_do_mapa_leva_para_a_comparacao(cliente_web, cupom_real):
    repo = Repositorio(cliente_web.BASE)
    repo.registrar_cupom(cupom_real)
    mercado = repo.registro_estabelecimentos[cupom_real.estabelecimento.cnpj]
    mercado.latitude, mercado.longitude = -16.65, -49.25
    repo.atualizar_estabelecimento(mercado)
    repo.salvar()

    html = cliente_web.app.test_client().get("/mapa").get_data(as_text=True)
    assert "/comparar?cnpj=" in html
    assert "/mercado/' +" in html          # "Ver preços" leva à página do mercado
    assert "Onde compensa comprar?" in html
    assert "painel-vale" not in html


# --------------------------------------------------------------------------
# Catálogo: produtos agrupados, nomes legíveis e telas de preços
# --------------------------------------------------------------------------

from tabao.catalogo import agrupar_produtos, nome_amigavel


@pytest.mark.parametrize("razao, esperado", [
    ("(38)CEMA CENTRAL MINEIRA ATACADISTA LTDA", "Cema Central Mineira Atacadista"),
    ("CARREFOUR COMERCIO E INDUSTRIA LTDA", "Carrefour"),
    ("SUPER DISTRIBUIDORA DE ALIMENTOS SILVA LTDA", "Super Distribuidora de Alimentos Silva"),
    ("ITAUCA DISTRIBUICAO S/A", "Itauca Distribuicao"),
    ("ATACADAO S.A.", "Atacadao"),
    ("MEGA ME SUPERMERCADO ME", "Mega Me Supermercado"),
    ("CENCOSUD BRASIL COMERCIAL SA", "Cencosud Brasil Comercial"),
])
def test_nome_amigavel(razao, esperado):
    assert nome_amigavel(razao) == esperado


def _obs(descricao, cnpj, preco, dia, nome="MERCADO X LTDA"):
    return PrecoObservado(descricao_original=descricao, cnpj=cnpj, nome_estabelecimento=nome,
                          preco=preco, unidade="un", observado_em=datetime(2026, 5, dia),
                          chave_cupom=f"c{dia}{cnpj}", categoria="carnes")


def test_produto_repetido_vira_uma_linha_com_o_preco_mais_recente():
    precos = [
        _obs("COXA S COXA FGO CONG", "A", 8.50, 1),
        _obs("COXA S COXA FGO CONG", "A", 8.78, 9),
        _obs("Coxa s coxa fgo cong", "A", 8.60, 5),
        _obs("COXA S COXA FGO CONG", "B", 7.99, 3, nome="OUTRO MERCADO EIRELI"),
    ]
    [produto] = agrupar_produtos(precos)
    assert produto.mercados == 2
    assert [(o.cnpj, o.preco, o.vezes) for o in produto.ofertas] == [("B", 7.99, 1), ("A", 8.78, 3)]
    assert produto.ofertas[0].mercado == "Outro Mercado"


def test_telas_de_precos_navegaveis(cliente_web, cupom_real):
    import re
    repo = Repositorio(cliente_web.BASE)
    repo.registrar_cupom(cupom_real)
    repo.salvar()
    cliente = cliente_web.app.test_client()
    cnpj = cupom_real.estabelecimento.cnpj

    html = cliente.get(f"/mercado/{cnpj}").get_data(as_text=True)
    assert "Cema Central Mineira Atacadista" in html
    assert "data-voltar" in html
    link = re.search(r'href="(/produto\?p=[^"]+)"', html).group(1)

    pagina = cliente.get(link.replace("&amp;", "&"))
    assert pagina.status_code == 200
    assert f"/mercado/{cnpj}" in pagina.get_data(as_text=True)

    categoria = cliente.get("/categorias/hortifruti").get_data(as_text=True)
    assert "/produto?p=" in categoria

    busca = cliente.get("/produtos?q=tomate").get_data(as_text=True)
    assert "/produto?p=" in busca

    assert cliente.get("/produto?p=nao-existe").status_code == 404
    assert cliente.get("/mercado/000").status_code == 404


# --------------------------------------------------------------------------
# Modo caixa: conferência do QR na hora e gravação direta
# --------------------------------------------------------------------------

def test_api_qr_aceita_portal_oficial_e_recusa_outro_site(cliente_web):
    cliente = cliente_web.app.test_client()
    ok = cliente.post("/api/qr", json={"url": URL_QR_REAL}).get_json()
    assert ok["ok"] and ok["chave"] == CHAVE_REAL and not ok["ja_na_base"]

    falso = URL_QR_REAL.replace("nfeweb.sefaz.go.gov.br", "golpe.example.com")
    recusa = cliente.post("/api/qr", json={"url": falso}).get_json()
    assert not recusa["ok"] and "portal" in recusa["erro"]

    assert not cliente.post("/api/qr", json={"url": "https://exemplo.com"}).get_json()["ok"]


def test_modo_direto_grava_sem_conferencia_e_volta_para_a_camera(web_com_sefaz_falsa, cupom_real):
    cliente = web_com_sefaz_falsa.app.test_client()
    resposta = cliente.post("/enviar", data={"url": URL_QR_REAL, "direto": "1"})
    assert resposta.status_code == 302
    assert "continuar=1" in resposta.location
    assert len(Repositorio(web_com_sefaz_falsa.BASE)) == len(cupom_real.itens)

    # O mesmo cupom de novo: avisa e continua no modo caixa, sem duplicar.
    de_novo = cliente.post("/enviar", data={"url": URL_QR_REAL, "direto": "1"})
    assert "continuar=1" in de_novo.location
    assert len(Repositorio(web_com_sefaz_falsa.BASE)) == len(cupom_real.itens)

    marcado = cliente.post("/api/qr", json={"url": URL_QR_REAL}).get_json()
    assert marcado["ja_na_base"]


def test_modo_direto_nao_grava_cupom_incoerente(web_com_sefaz_falsa, cupom_real):
    cupom_real.itens[0].valor_total = 0
    resposta = web_com_sefaz_falsa.app.test_client().post(
        "/enviar", data={"url": URL_QR_REAL, "direto": "1"})
    assert "continuar=1" in resposta.location
    assert not Path(web_com_sefaz_falsa.BASE).exists()



def test_cupom_gravado_poe_o_mercado_no_mapa(web_com_sefaz_falsa, monkeypatch, cupom_real):
    chamados = []

    def localizar(repo, estabelecimento, *a, **k):
        chamados.append(estabelecimento.cnpj)
        estabelecimento.latitude, estabelecimento.longitude = -16.65, -49.25
        estabelecimento.precisao = "endereco"
        repo.atualizar_estabelecimento(estabelecimento)
        return True

    monkeypatch.setattr(web_com_sefaz_falsa, "localizar_estabelecimento", localizar)
    web_com_sefaz_falsa.app.test_client().post("/enviar", data={"url": URL_QR_REAL, "direto": "1"})

    assert chamados == [cupom_real.estabelecimento.cnpj]
    mercado = Repositorio(web_com_sefaz_falsa.BASE).registro_estabelecimentos[chamados[0]]
    assert mercado.localizado


def test_falha_ao_localizar_nao_impede_a_gravacao(web_com_sefaz_falsa, monkeypatch, cupom_real):
    def quebra(*a, **k):
        raise ConnectionError("BrasilAPI fora do ar")

    monkeypatch.setattr(web_com_sefaz_falsa, "localizar_estabelecimento", quebra)
    resposta = web_com_sefaz_falsa.app.test_client().post(
        "/enviar", data={"url": URL_QR_REAL, "direto": "1"})
    assert resposta.status_code == 302
    assert len(Repositorio(web_com_sefaz_falsa.BASE)) == len(cupom_real.itens)


# --------------------------------------------------------------------------
# Padronização: categoria pelo tipo do produto e junção entre mercados
# --------------------------------------------------------------------------

from tabao.padronizacao import padronizar


@pytest.mark.parametrize("descricao, categoria", [
    ("AGUA SANIT POLIT 2L", "limpeza"),
    ("AGUA SANITARIA YPE GL 5L", "limpeza"),
    ("BEB GATORADE LIMAO 500ML", "bebidas"),
    ("BEB GATORADE MARACUJA 500ML", "bebidas"),
    ("DETERGENTE LIMPOL FR 500ML LIMAO", "limpeza"),
    ("DET OESTE 500ML MACA", "limpeza"),
    ("FLANELA COPALIMPA 30X50CM LARANJA", "limpeza"),
    ("PANO PRATO COPALIMPA 66X44CM XADREZ", "limpeza"),
    ("PICOLE KIDS BLUE ICE PINTA LINGUA", "congelados"),
    ("PICOLE FR LIMAO", "congelados"),
    ("PAO QUEIJO TRAD GERM", "padaria"),
    ("PAO LEITE SEVEN BOYS", "padaria"),
    ("PETI SUI CHA CH 320G", "laticinios"),
    ("MANT S SAL CARREFOUR", "laticinios"),
    ("OLEO ESSEN EUC 120ML", "casa"),
    ("PIPOCA MICROONDAS SINHA 90GR MANTEIGA CINE", "mercearia"),
    ("CERV HEINEK 330ml FD", "bebidas"),
    ("SBT PHEBO 90G ROSAS", "higiene"),
    ("CD COLG TOT 90G ANTI", "higiene"),
    ("CAMISETA MC DISNEY P", "vestuario"),
    ("IOG NAT NESTLE INTEG", "laticinios"),
    ("ARR TIO JORGE T1 5kg", "mercearia"),
])
def test_categoria_pelo_tipo_do_produto(descricao, categoria):
    assert cat.categorizar(descricao) == categoria


@pytest.mark.parametrize("a, b", [
    ("BEB ENERG EXTRA POWER TRAD PET 2L", "EN EX POW TR 2l UN"),
    ("DETERGENTE LIMPOL FR 500ML LIMAO", "DET LIMPOL LIM 500ML"),
    ("OVO BCO GRANDE C/30", "OVO DA FAMILIA BDJ PVC C/30UN BCO GRANDE"),
    ("CEBOLA BRANCA Kg KG", "CEBOLA UNIAO kg"),
    ("AGUA MINERAL 500ML", "AGUA M MIN 500ml UN"),
])
def test_mesmo_produto_em_mercados_diferentes(a, b):
    assert padronizar(a).familia == padronizar(b).familia
    assert padronizar(a).tamanho == padronizar(b).tamanho


@pytest.mark.parametrize("a, b", [
    ("ENERG MONS 473ml UN", "BEB ENERG MONSTER LT 473ML Z/ACUC GREEN"),   # comum x zero
    ("REF COCA COLA 1,5l UN", "COCA COLA PET 2l UN"),                     # tamanhos
    ("DET LIMPOL COC 500ML", "DET LIMPOL LIM 500ML"),                     # sabores
    ("LEITE UHT SEMI ITALA", "LEITE UHT ITALAC INT 1L"),                  # semi x integral
    ("IOG NAT NESTLE INTEG", "IOG LIQ NESTLE VIT"),                       # natural x líquido
    ("AGUA COM GAS 500ML U", "AGUA MINERAL 500ML"),                       # com x sem gás
])
def test_produtos_diferentes_nao_se_juntam(a, b):
    pa, pb = padronizar(a), padronizar(b)
    assert (pa.familia, pa.tamanho) != (pb.familia, pb.tamanho)


def test_nome_padronizado_legivel():
    assert padronizar("BEB GATORADE LIMAO 500ML").nome == "Isotônico Limão Gatorade 500 ml"
    assert padronizar("P FORMA S BOYS 450G").nome == "Pão de forma Seven Boys 450 g"
    assert padronizar("PAPEL HIG FD MAX 30M LV24PG21 NEUTRO").tamanho is None   # 30 metros


def test_catalogo_mostra_e_compara_o_preco_do_cupom():
    precos = [
        _obs("BALA DURA HALLS CERE", "A", 1.49, 1),
        _obs("BALA HALLS 27,5GR PQ CEREJA 2.0", "B", 50.55, 2),
        _obs("BEB ENERG EXTRA POWER TRAD PET 2L", "C", 5.50, 3),
        _obs("EN EX POW TR 2l UN", "D", 5.45, 4),
    ]
    precos[1].unidade = "un. padrão"          # gravado por kg: 50,55 x 0,0275 kg
    grupos = agrupar_produtos(precos)
    extra = [g for g in grupos if "Extra Power" in g.descricao]
    [halls] = [g for g in grupos if "Halls" in g.descricao]
    assert len(extra) == 1 and extra[0].mercados == 2
    # Os dois na base do cupom: o preço do pacote, não o do quilo.
    assert sorted(o.preco for o in halls.ofertas) == [1.39, 1.49]
    assert all(o.unidade == "un." for o in halls.ofertas)


def test_granel_nao_se_mistura_com_embalagem():
    precos = [_obs("CEBOLA UNIAO kg", "A", 7.99, 1), _obs("CEBOLA CRFO KG", "B", 8.99, 2)]
    for p in precos:
        p.unidade = "KG"
    [cebola] = agrupar_produtos(precos)
    assert cebola.mercados == 2 and cebola.ofertas[0].unidade == "kg"


def test_linhas_diferentes_da_mesma_marca_nao_se_juntam():
    assert padronizar("CD COLG TOT 90G ANTI").familia != padronizar("COLG CR PRO ALIV L3P2").familia
    assert padronizar("SAB BARRA GLIC PHEBO").familia != padronizar("SBT PHEBO 90G ROSAS").familia


def test_mapa_nao_casa_mercado_por_nome_com_o_openstreetmap(cliente_web, cupom_real):
    # O cupom do CEMA sem localização própria: mesmo havendo um "CEMA" no
    # OpenStreetMap embarcado, o mercado não pode ir para aquele ponto.
    repo = Repositorio(cliente_web.BASE)
    repo.registrar_cupom(cupom_real)
    repo.salvar()
    assert cliente_web._mercados_com_precos(Repositorio(cliente_web.BASE)) == []

    mercado = repo.registro_estabelecimentos[cupom_real.estabelecimento.cnpj]
    mercado.latitude, mercado.longitude, mercado.precisao = -16.6537, -49.2532, "cep"
    repo.atualizar_estabelecimento(mercado)
    repo.salvar()
    [ponto] = cliente_web._mercados_com_precos(Repositorio(cliente_web.BASE))
    assert (ponto.latitude, ponto.longitude) == (-16.6537, -49.2532)


def test_mercado_sem_endereco_no_cupom_ainda_e_localizavel(tmp_path, cupom_real):
    cupom_real.estabelecimento.endereco = ""
    repo = Repositorio(tmp_path / "precos.json")
    repo.registrar_cupom(cupom_real)
    assert [e.cnpj for e in repo.estabelecimentos_sem_local()] == [cupom_real.estabelecimento.cnpj]


def test_relocalizar_um_mercado_pelo_cnpj(cliente_web, monkeypatch, cupom_real):
    repo = Repositorio(cliente_web.BASE)
    repo.registrar_cupom(cupom_real)
    mercado = repo.registro_estabelecimentos[cupom_real.estabelecimento.cnpj]
    mercado.latitude, mercado.longitude, mercado.precisao = -16.70, -49.29, "rua"   # ponto errado
    repo.atualizar_estabelecimento(mercado)
    repo.salvar()

    def localizar(repo, estabelecimento, *a, **k):
        estabelecimento.latitude, estabelecimento.longitude = -16.6537, -49.2532
        estabelecimento.precisao = "endereco"
        repo.atualizar_estabelecimento(estabelecimento)
        return True

    monkeypatch.setattr(cliente_web, "localizar_estabelecimento", localizar)
    cnpj = cupom_real.estabelecimento.cnpj
    cliente_web.app.test_client().post(f"/mapa/localizar?cnpj={cnpj}")
    corrigido = Repositorio(cliente_web.BASE).registro_estabelecimentos[cnpj]
    assert (corrigido.latitude, corrigido.longitude) == (-16.6537, -49.2532)
    assert cliente_web.app.test_client().post("/mapa/localizar?cnpj=999").status_code == 404


def test_tipo_do_logradouro_vai_na_busca(monkeypatch):
    from tabao import mapa
    pedidos = []
    monkeypatch.setattr(mapa, "_consultar_nominatim", lambda p: pedidos.append(p) or None)
    monkeypatch.setattr(mapa, "coordenadas_do_cep", lambda cep: (-16.67, -49.25, "rua"))
    monkeypatch.setattr(mapa, "INTERVALO_ENTRE_CHAMADAS", 0)
    achado = mapa.geocodificar_por_cep("74010010", "GOIAS", "2151", "GOIANIA", "AVENIDA")
    assert pedidos[0]["street"] == "2151 AVENIDA GOIAS"
    assert achado == (-16.67, -49.25, "rua")


@pytest.mark.parametrize("descricao, corte", [
    ("ACEM BOV KG", "Acém"),
    ("PATINHO BOVINO RESF KG", "Patinho"),
    ("CX MOLE KG", "Coxão mole"),
    ("CONTRA FILE KG", "Contrafilé"),
    ("FILE DE COSTELA BO KG", "Costela bovina"),
    ("MUSC BOV PED KG", "Músculo"),
    ("PICANHA BOV KG", "Picanha"),
    ("CARNE MOIDA PATINHO KG", "Carne moída"),
    ("CARNE BOVINA KG", "Carne bovina (corte não informado)"),
])
def test_carne_bovina_identifica_o_corte(descricao, corte):
    padrao = padronizar(descricao)
    assert padrao.tipo == corte and padrao.categoria == "carnes"


def test_cortes_diferentes_nao_se_juntam():
    assert padronizar("ACEM BOV KG").familia != padronizar("ALCATRA BOV KG").familia
    assert padronizar("PATINHO KG").familia == padronizar("PATINHO BOVINO RESF KG").familia


def test_so_aceita_a_rua_do_endereco_oficial():
    from tabao.mapa import _mesma_rua
    assert _mesma_rua("Avenida Goiás", "GOIAS")
    assert _mesma_rua("Avenida República do Líbano", "REPUBLICA DO LIBANO")
    assert not _mesma_rua("Jardim Goiás", "AVENIDA DEPUTADO JAMEL CECILIO")
    assert not _mesma_rua("Rua 27", "PORTUGAL")


def test_trecho_da_avenida_no_bairro_oficial(monkeypatch):
    from tabao import mapa
    trechos = [
        {"lat": "-16.646", "lon": "-49.265", "address": {"road": "Avenida Goiás", "suburb": "Residencial Morumbi"}},
        {"lat": "-16.666", "lon": "-49.260", "address": {"road": "Avenida Goiás", "suburb": "Setor Central"}},
        {"lat": "-16.700", "lon": "-49.230", "address": {"road": "Rua Goiás", "suburb": "Jardim Goiás"}},
    ]
    monkeypatch.setattr(mapa, "_requisitar", lambda *a, **k: trechos)
    assert mapa.geocodificar_rua("AVENIDA", "GOIAS", "GOIANIA", "SET CENTRAL") == (-16.666, -49.260, "rua")
    # Sem bairro que case, fica o primeiro trecho da rua certa (nunca o bairro Jardim Goiás).
    assert mapa.geocodificar_rua("AVENIDA", "GOIAS", "GOIANIA", "VILA NOVA") == (-16.646, -49.265, "rua")


def test_loja_pelo_nome_so_vale_na_rua_oficial(monkeypatch):
    from tabao import mapa
    lojas = [
        {"lat": "-16.7146", "lon": "-49.2573", "address": {"road": "Rua 1034", "suburb": "Jardim das Esmeraldas"}},
        {"lat": "-16.6611", "lon": "-49.2619", "address": {"road": "Avenida Goiás", "suburb": "Setor Central"}},
        {"lat": "-16.7133", "lon": "-49.2344", "address": {"road": "Avenida I", "suburb": "Jardim Goiás"}},
    ]
    monkeypatch.setattr(mapa, "_requisitar", lambda *a, **k: lojas)
    assert mapa.loja_na_rua("ATACADAO COSTA", "GOIAS", "GOIANIA", "SET CENTRAL") == (-16.6611, -49.2619, "endereco")
    # Nenhuma loja da rede na rua oficial: não arrisca.
    assert mapa.loja_na_rua("ATACADAO COSTA", "PORTUGAL", "GOIANIA", "SETOR MARISTA") is None


def test_google_so_entra_com_chave_e_na_rua_oficial(monkeypatch):
    from tabao import mapa
    resposta = {"status": "OK", "results": [
        {"types": ["route"], "geometry": {"location": {"lat": -16.70, "lng": -49.20}},
         "address_components": [{"long_name": "Rua Qualquer", "types": ["route"]}]},
        {"types": ["street_address"], "geometry": {"location": {"lat": -16.7349, "lng": -49.2357}},
         "address_components": [{"long_name": "Avenida Bela Vista", "types": ["route"]}]},
    ]}
    monkeypatch.setattr(mapa, "_requisitar", lambda *a, **k: resposta)

    monkeypatch.delenv("GOOGLE_MAPS_KEY", raising=False)
    assert mapa.geocodificar_google("AVENIDA", "BELA VISTA", "1077", "", "GOIANIA", "") is None

    monkeypatch.setenv("GOOGLE_MAPS_KEY", "chave-de-teste")
    assert mapa.geocodificar_google("AVENIDA", "BELA VISTA", "1077", "JARDIM BELA VISTA",
                                    "GOIANIA", "74863-050") == (-16.7349, -49.2357, "endereco")

def test_listas_privadas_unidades_e_persistencia(web_contas):
    from bs4 import BeautifulSoup

    ana = web_contas.app.test_client()
    bia = web_contas.app.test_client()
    assert ana.get("/listas").status_code == 302
    _cadastrar(ana)
    _cadastrar(bia, "bia@exemplo.com")
    csrf = _csrf(ana, "/listas")
    resposta = ana.post("/listas", data={"nome": "Compra semanal", "csrf": csrf})
    assert resposta.status_code == 302
    lista = resposta.location
    assert "📋" in ana.get("/listas").get_data(as_text=True)
    assert bia.get(lista).status_code == 404
    assert "Compra semanal" not in bia.get("/listas").get_data(as_text=True)
    assert bia.post(lista, data={"csrf": _csrf(bia, "/listas"), "produto": "Arroz",
                                "quantidade": "1", "unidade": "KG"}).status_code == 404

    for produto in ("Arroz", "Leite"):
        url = lista + "?q=" + produto
        html = BeautifulSoup(ana.get(url).data, "html.parser")
        assert html.select_one("select[name=unidade]") is None
        assert html.select_one("label[for=quantidade]")
        assert ana.post(url, data={"csrf": csrf, "produto": produto,
                                   "quantidade": "1,25"}).status_code == 302
    for quantidade in ("0", "-1", "NaN"):
        resposta = ana.post(lista, data={"csrf": csrf, "produto": "Arroz", "quantidade": quantidade})
        assert resposta.status_code == 200
    assert ana.post(lista, data={"csrf": "não-válido"}).status_code == 400
    ana.post("/sair", data={"csrf": csrf})
    ana.post("/entrar", data={"csrf": _csrf(ana, "/entrar"), "email": "ana@exemplo.com",
                              "senha": "senha-forte-1"})
    html = ana.get(lista)
    assert html.cache_control.no_store
    itens = BeautifulSoup(html.data, "html.parser").select("section li")
    assert len(itens) == 2 and all("1,25" in item.text for item in itens)


def test_historico_por_conta_e_reenvio(web_contas, web_com_sefaz_falsa, cupom_real):
    import re

    ana = web_contas.app.test_client()
    bia = web_contas.app.test_client()
    assert ana.get("/meus-cupons").status_code == 302
    _cadastrar(ana)
    _cadastrar(bia, "bia@exemplo.com")
    csrf = _csrf(ana, "/enviar")
    resposta = ana.post("/enviar", data={"csrf": csrf, "url": URL_QR_REAL})
    token = re.search(r'name="cupom" value="([^"]+)"', resposta.get_data(as_text=True)).group(1)
    assert ana.post("/confirmar", data={"cupom": token}).status_code == 400
    assert ana.post("/confirmar", data={"csrf": csrf, "cupom": token}).status_code == 302
    sufixo = "Cupom final " + cupom_real.chave[-6:]
    assert sufixo in ana.get("/meus-cupons").get_data(as_text=True)
    assert sufixo not in bia.get("/meus-cupons").get_data(as_text=True)
    dados = {"csrf": _csrf(bia, "/enviar"), "url": URL_QR_REAL, "direto": "1"}
    for _ in range(2):
        assert bia.post("/enviar", data=dados).status_code == 302
    historico = bia.get("/meus-cupons")
    assert historico.cache_control.no_store
    assert historico.get_data(as_text=True).count(sufixo) == 1
    with web_contas.app.app_context():
        assert len(web_contas.repositorio()) == len(cupom_real.itens)


def test_mapa_vazio_convida_a_enviar_cupom(cliente_web):
    import json
    html = cliente_web.app.test_client().get("/mapa").get_data(as_text=True)
    pontos = json.loads(html.split("const LOCAIS = ", 1)[1].split(";\n", 1)[0])
    assert pontos == []
    assert "Enviar primeiro cupom" in html


def test_lista_busca_por_nome_sem_acentos(web_contas):
    cliente = web_contas.app.test_client()
    _cadastrar(cliente)
    url = cliente.post("/listas", data={"nome": "Mercado", "csrf": _csrf(cliente, "/listas")}).location
    assert "Açúcar" in cliente.get(url + "?q=acu").get_data(as_text=True)
    assert "Nenhum produto encontrado" in cliente.get(url + "?q=inexistente").get_data(as_text=True)
    assert cliente.post(url, data={"csrf": _csrf(cliente, "/listas"), "produto": "inexistente",
                                  "quantidade": "1", "unidade": "KG"}).status_code == 400


def test_pacotes_na_lista_sem_seletor_de_medida(web_contas, monkeypatch):
    monkeypatch.setattr(web_contas, "produtos_para_lista", lambda _: {"Arroz 5 kg": "solido"})
    c = web_contas.app.test_client()
    _cadastrar(c)
    url = c.post("/listas", data={"nome": "Semana", "csrf": _csrf(c, "/listas")}).location
    token = _csrf(c, "/listas")
    assert "Número de embalagens" in c.get(url, query_string={"q": "Arroz 5 kg"}).get_data(as_text=True)
    for qtd, esperado in (("0,5", 200), ("0", 200), ("2", 302)):
        assert c.post(url, data={"csrf": token, "produto": "Arroz 5 kg",
                                 "quantidade": qtd}).status_code == esperado
    assert "2 embalagens" in c.get(url).get_data(as_text=True)


def test_cadastro_sem_cupom_permanece_pesquisavel(cliente_web):
    import json
    cliente = cliente_web.app.test_client()
    mapa = cliente.get("/mapa").get_data(as_text=True)
    pontos = json.loads(mapa.split("const LOCAIS = ", 1)[1].split(";\n", 1)[0])
    assert len({p["cnpj"] for p in pontos}) == len(pontos)
    filial = cliente_web.cadastro_goiania()[0]
    assert filial["cnpj"] not in {p["cnpj"] for p in pontos}
    html = cliente.get("/mapa/cadastros", query_string={"q": filial["cnpj"]}).get_data(as_text=True)
    assert filial["cnpj"] in html and "Google Maps" in html

def test_compra_planejada_fluxo(web_contas, web_com_sefaz_falsa, cupom_real):
    from bs4 import BeautifulSoup
    cliente = web_contas.app.test_client()
    _cadastrar(cliente)
    csrf = _csrf(cliente, "/listas")
    lista = cliente.post("/listas", data={"csrf":csrf,"nome":"Semana"}).location
    assert cliente.post("/enviar", data={"csrf":csrf,"url":URL_QR_REAL,"direto":"1"}).status_code == 302
    produtos = web_contas.produtos_para_lista
    with web_contas.app.app_context():
        catalogo = produtos(web_contas.repositorio().precos)
    nome = next(n for n in catalogo if web_contas.extrair_embalagem(n))
    cliente.post(lista, data={"csrf":csrf,"produto":nome,"quantidade":"1"})
    comprar = lista + "/comprar"
    pagina = BeautifulSoup(cliente.get(comprar).data, "html.parser")
    item = pagina.select_one("input[name=item]")["value"]
    for dados in ({"acao":"quantidade","quantidade":"2"},{"acao":"marcar","comprado":"1"}):
        assert cliente.post(comprar,data={"csrf":csrf,"item":item,**dados}).status_code == 302
    assert "1 de 1" in cliente.get(comprar).get_data(as_text=True)
    comparar = lista+"/comparar"
    assert "Lista completa" in cliente.get(comparar).get_data(as_text=True)
    assert cliente.post(comparar,data={"csrf":csrf,"salvar":cupom_real.estabelecimento.cnpj}).status_code == 302
    assert cliente.post(comprar,data={"csrf":csrf,"item":item,"acao":"remover"}).status_code == 302
    assert "0 de 0" in cliente.get(comprar).get_data(as_text=True)
    resposta = cliente.post(lista+"/conferir",data={"csrf":csrf,"nota":cupom_real.chave})
    assert resposta.status_code == 200
    html = resposta.get_data(as_text=True)
    assert "365,31" in html and "Estimativa guardada" in html and nome in html
    estranho = web_contas.app.test_client()
    _cadastrar(estranho,"intruso@teste.com")
    assert estranho.get(comparar).status_code == 404
    propria = estranho.post("/listas",data={"nome":"Outra","csrf":_csrf(estranho,"/listas")}).location
    assert estranho.post(propria+"/conferir",data={"csrf":_csrf(estranho,"/listas"),"nota":cupom_real.chave}).status_code == 404


def test_comparar_lista_cobertura_embalagens_e_trajeto():
    from datetime import datetime
    from tabao import compras
    from tabao.modelos import PrecoObservado
    def preco(cnpj, desc, valor, categoria):
        return PrecoObservado(desc, cnpj, cnpj, valor, "un. padrão", datetime(2026,11,25),
                              "", item_cesta=categoria)
    precos = [preco("A", "ARROZ 5KG", 4, "arroz"), preco("B", "ARROZ 5KG", 3, "arroz"),
              preco("A", "LEITE 1L", 6, "leite")]
    itens = compras.plano([(1,"Arroz",6,"KG",False),(2,"Leite",1000,"ML",False)])
    a,b = compras.comparar_lista(itens, precos, {"A":(-16.65,-49.25)},(-16.60,-49.25),10,6)
    assert a["cnpj"] == "A" and a["subtotal"] == 46
    assert a["viagem"] > 0 and a["total"] == round(46+a["viagem"],2)
    assert b["cnpj"] == "B" and b["subtotal"] == 30 and b["total"] is None


def test_conferencia_respeita_embalagem_e_nao_duplica_quantidade():
    from tabao.compras import conferir
    lista = [{"nome":"Arroz 5 kg","unidade":"emb","qtd":1},
             {"nome":"Arroz","unidade":"KG","qtd":3}]
    nota = {"itens":[{"descricao":"ARROZ 1KG","unidade":"UN","quantidade":2,"valor_total":10}]}
    (pacote, granel), extras = conferir(lista,nota)
    assert pacote["achado"] == 0 and granel["achado"] == 2 and granel["pago"] == 10
    assert not extras

def test_mercado_lista_comparador_e_exclusao(web_contas, web_com_sefaz_falsa, cupom_real):
    from bs4 import BeautifulSoup

    cliente = web_contas.app.test_client()
    _cadastrar(cliente)
    token = _csrf(cliente, "/listas")
    cliente.post("/enviar", data={"csrf":token, "url":URL_QR_REAL, "direto":"1"})
    loja = "/mercado/" + cupom_real.estabelecimento.cnpj
    pagina = BeautifulSoup(cliente.get(loja).data, "html.parser")
    adicionar = pagina.select_one('a[aria-label^="Adicionar "]')
    escolher = BeautifulSoup(cliente.get(adicionar["href"]).data, "html.parser")
    produto = escolher.select_one('input[name="produto"]')["value"]
    r = cliente.post("/listas", data={"csrf":token,"nome":"Feira do sábado","produto":produto})
    lista = r.location.split("?")[0]
    identificador = lista.rsplit("/",1)[1]
    assert produto in cliente.get(r.location).get_data(as_text=True)
    assert cliente.post(lista,data={"csrf":token,"produto":produto,"quantidade":"1"}).status_code == 302
    resp = cliente.get("/comparar")
    assert "Feira do sábado" in resp.get_data(as_text=True)
    caminho = "/comparar?lista="+identificador
    r = cliente.post(caminho,data={"csrf":token,"lat":"-16.68","lon":"-49.25"})
    assert r.status_code == 200
    assert "Feira do sábado" in r.get_data(as_text=True) and "Resultado da comparação" in r.get_data(as_text=True)
    outro = web_contas.app.test_client()
    _cadastrar(outro,"outra@teste.com")
    assert outro.get(caminho).status_code == 404
    assert outro.post(lista+"/excluir",data={"csrf":_csrf(outro,"/listas"),"confirmar":"sim"}).status_code == 404
    assert cliente.post(lista+"/excluir",data={"confirmar":"sim"}).status_code == 400
    assert cliente.post(lista+"/excluir",data={"csrf":token}).status_code == 400
    assert cliente.post(lista+"/excluir",data={"csrf":token,"confirmar":"sim"}).status_code == 302
    assert cliente.get(lista).status_code == 404
    assert cupom_real.chave[-6:] in cliente.get("/meus-cupons").get_data(as_text=True)

def test_repetir_filtrar_e_orcar(web_contas, web_com_sefaz_falsa, cupom_real):
    c = web_contas.app.test_client()
    _cadastrar(c)
    token = _csrf(c, "/listas")
    c.post("/enviar", data={"csrf": token, "url": URL_QR_REAL, "direto": "1"})
    r = c.post("/meus-cupons/repetir", data={"csrf": token, "nota": cupom_real.chave})
    assert r.status_code == 302
    assert "Compra de " in c.get(r.location).get_data(as_text=True)
    comparar = r.location + "/comparar"
    html = c.post(comparar, data={"csrf": token, "dias": "7", "orcamento": "123,45"}).get_data(as_text=True)
    assert "Sem preço" in html and "Saldo indisponível" in html
    assert "123,45" in c.get(comparar).get_data(as_text=True)
    assert c.post(comparar, data={"csrf": token, "dias": "6"}).status_code == 400
    outro = web_contas.app.test_client()
    _cadastrar(outro, "outro@teste.com")
    assert outro.post("/meus-cupons/repetir", data={"csrf": _csrf(outro, "/listas"), "nota": cupom_real.chave}).status_code == 404
