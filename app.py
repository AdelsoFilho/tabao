"""
TáBão — interface web do MVP.

Roda sobre exatamente o mesmo pipeline da linha de comando: nenhuma regra de
negócio vive aqui. Esta camada só recebe a foto, chama os módulos e apresenta
o resultado.

    python app.py     e abra http://localhost:5000
"""

import json
import logging
import os
import secrets
import re
from decimal import Decimal
from filelock import FileLock, Timeout
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)

# Permite rodar "python tabao/app.py" a partir do diretório acima.
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tabao import compras, sefaz
from tabao.catalogo import (agrupar_produtos, produtos_para_lista, nome_amigavel,
                            produto_por_chave)
from tabao.categorias import nome_da_categoria, todas_as_categorias
from tabao.cesta import cesta_comparavel, estatisticas_do_item, montar_ranking
from tabao.categorias import categorizar
from tabao.chave import ChaveInvalidaError, interpretar
from tabao.produtos import extrair_embalagem, normalizar, CESTA_BASICA, classificar, nome_do_item
from tabao.qrcode_nfce import QRCodeInvalidoError, interpretar_url, ler_de_imagem
from tabao.mapa import (cadastro_goiania, CacheMapa, MapaError, TIPOS_OSM, importar_area,
                        locais_dos_estabelecimentos, localizar_estabelecimento,
                        localizar_estabelecimentos)
from tabao.rota import (CONSUMO_PADRAO_KM_L, PRECO_COMBUSTIVEL_PADRAO, avaliar,
                       calcular_trajeto, compensa_ir, custo_do_trajeto)
from tabao.banco import BancoError, criar_repositorio
from tabao.contas import (COMBUSTIVEIS, CONSUMO_MEDIO_KM_L, SENHA_MINIMA, ContaError,
                          Usuario, gerar_hash, ler_veiculo, normalizar_email,
                          senha_confere, validar_cadastro)
from tabao.limite import LimitadorDeTaxa
from tabao.validacao import CupomInvalidoError, validar_cupom
from tabao.repositorio import Repositorio, matriz_precos

app = Flask(__name__)

# Em produção os logs vão para o painel da hospedagem; INFO basta para ver
# falhas da SEFAZ e do banco sem afogar o que importa.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
app.logger.setLevel(logging.INFO)


def _ligar_monitoramento() -> None:
    """
    Envia erros ao Sentry quando SENTRY_DSN está definida.

    Opcional de propósito: sem a variável (ou sem o pacote) o app roda igual.
    Com ela, uma mudança de layout da SEFAZ aparece como alerta, em vez de ser
    descoberta por um usuário.
    """
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return
    try:
        import sentry_sdk
    except ImportError:
        app.logger.warning("SENTRY_DSN definida, mas sentry-sdk não está instalado.")
        return
    # send_default_pii=False: nada de IP ou dados do usuário no Sentry (LGPD).
    sentry_sdk.init(dsn=dsn, traces_sample_rate=0.0, send_default_pii=False)


_ligar_monitoramento()

# Cada envio vira duas consultas à SEFAZ: limitar protege o IP do servidor.
LIMITE_ENVIOS = LimitadorDeTaxa(limite=10, janela=60)
LIMITE_CONFIRMACOES = LimitadorDeTaxa(limite=10, janela=60)
# Tentativas de senha: barra quem tenta adivinhar a senha de alguém.
LIMITE_LOGIN = LimitadorDeTaxa(limite=8, janela=300)
LIMITE_CADASTRO = LimitadorDeTaxa(limite=5, janela=3600)


def _origem() -> str:
    """IP de quem pediu. Atrás do proxy da Vercel/Render, vem no cabeçalho."""
    encaminhado = request.headers.get("X-Forwarded-For", "")
    return encaminhado.split(",")[0].strip() or request.remote_addr or "?"


def _muitos_pedidos():
    app.logger.warning("Limite de envios atingido por %s em %s", _origem(), request.path)
    return render_template(
        "erro.html",
        titulo="Calma, muitos envios seguidos",
        mensagem="Você enviou vários cupons em pouco tempo. Espere um minuto "
                 "e tente de novo.",
    ), 429

# Hospedagens que definem essa variável por conta própria. Serve só para
# distinguir "está publicado" de "está na máquina de alguém".
MARCAS_DE_HOSPEDAGEM = ("VERCEL", "RENDER", "RAILWAY_ENVIRONMENT", "DYNO")


def _chave_secreta() -> str:
    """
    Chave que assina o cupom entre a conferência e a gravação.

    Não existe valor padrão de propósito. A rota /confirmar grava o que vier
    dentro do token assinado, sem reconsultar a SEFAZ: com uma chave fixa e
    publicada junto do código, qualquer pessoa forjaria um cupom com os preços
    que quisesse e o gravaria na base, sem nunca passar por um QR Code.

    Publicado, a ausência da variável é erro de configuração e o aplicativo se
    recusa a subir. Fora de hospedagem, sorteia uma chave para a execução
    atual: o desenvolvimento segue funcionando e nada assinado sobrevive ao
    reinício.
    """
    chave = os.environ.get("SECRET_KEY", "").strip()
    if chave:
        return chave

    hospedagem = next((n for n in MARCAS_DE_HOSPEDAGEM if os.environ.get(n)), None)
    if hospedagem:
        raise RuntimeError(
            f"SECRET_KEY não está definida e {hospedagem} foi detectado. "
            'Gere uma chave com \'python -c "import secrets; '
            "print(secrets.token_urlsafe(48))\"' e cadastre nas variáveis de "
            "ambiente da hospedagem."
        )

    print(
        "AVISO: SECRET_KEY não definida. Usando chave sorteada para esta "
        "execução; cupons em conferência não sobrevivem ao reinício.",
        file=sys.stderr,
    )
    return secrets.token_urlsafe(48)


app.secret_key = _chave_secreta()
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB por foto

# Sessão de login: cookie assinado, inacessível ao JavaScript, que não viaja
# em requisições de outros sites e, publicado, só por HTTPS.
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=any(os.environ.get(n) for n in MARCAS_DE_HOSPEDAGEM),
)

# DADOS_DIR permite apontar para um disco persistente na hospedagem.
# Sem ele, usa a pasta ao lado do código.
_PADRAO = Path(__file__).resolve().parent / "dados"
DADOS = Path(os.environ.get("DADOS_DIR", _PADRAO))
BASE = DADOS / "precos.json"
MAPA = DADOS / "mapa.json"

# Tempo de vida do cupom lido e ainda não confirmado.
VALIDADE_CUPOM_SEGUNDOS = 30 * 60


def _assinador():
    """
    Serializador assinado para o cupom que aguarda confirmação.

    Em hospedagem serverless não existe memória compartilhada entre
    requisições: cada uma pode cair em outra instância. Por isso o cupom viaja
    dentro do formulário, e não em um dicionário do processo.

    A assinatura (mesma técnica das sessões do Flask) impede que alguém edite
    os preços no caminho entre a conferência e a confirmação — o que
    contaminaria a base colaborativa.
    """
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(app.secret_key, salt="tabao-cupom")


def empacotar_cupom(cupom) -> str:
    return _assinador().dumps(cupom.para_dicionario())


def desempacotar_cupom(token: str):
    """Devolve o Cupom assinado, ou None se estiver adulterado ou vencido."""
    from itsdangerous import BadSignature, SignatureExpired

    from tabao.modelos import Cupom

    try:
        dados = _assinador().loads(token, max_age=VALIDADE_CUPOM_SEGUNDOS)
    except SignatureExpired:
        return None
    except BadSignature:
        return None

    try:
        return Cupom.de_dicionario(dados)
    except (KeyError, TypeError, ValueError):
        return None


def repositorio():
    """
    Repositório do ambiente: Postgres quando há DATABASE_URL, JSON quando não.

    Uma instância por requisição mantém o código simples e evita conexão
    compartilhada entre threads do servidor. Fica guardada em `g` para que
    chamadas repetidas na mesma requisição não abram conexões extras, e é
    fechada no fim da requisição (ver `fechar_repositorio`).
    """
    if "repo" not in g:
        if "trava_base" not in g and not os.environ.get("DATABASE_URL", "").strip():
            # O JSON local é compartilhado entre requisições de leitura e escrita.
            Path(BASE).parent.mkdir(parents=True, exist_ok=True)
            trava = FileLock(str(BASE) + ".lock", timeout=10)
            try:
                trava.acquire()
            except Timeout as erro:
                raise BancoError("A base local está ocupada.") from erro
            g.trava_base = trava
        g.repo = criar_repositorio(BASE)
    return g.repo


# --------------------------------------------------------------------------
# Contas de usuário
# --------------------------------------------------------------------------

def usuario_atual():
    """O usuário logado nesta requisição, ou None."""
    if "usuario" not in g:
        id_ = session.get("usuario_id")
        g.usuario = repositorio().usuario_por_id(id_) if id_ else None
        if id_ and g.usuario is None:
            session.pop("usuario_id", None)   # conta que não existe mais
    return g.usuario


def _token_csrf() -> str:
    """Token por sessão que prova que o formulário saiu do próprio TáBão."""
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _conferir_csrf() -> None:
    enviado = request.form.get("csrf", "")
    if not enviado or not enviado.isascii() or not secrets.compare_digest(enviado, session.get("csrf", "")):
        abort(400)


def _destino_seguro(destino: str) -> str:
    """Só volta para páginas do próprio site (evita redirecionar para golpes)."""
    if destino and destino.startswith("/") and not destino.startswith("//") and "\\" not in destino and all(ord(c) >= 32 for c in destino):
        return destino
    return url_for("inicio")


@app.context_processor
def contexto_conta():
    try:
        usuario = usuario_atual()
    except BancoError:
        # A página de erro do próprio banco não pode depender do banco.
        usuario = None
    return {"usuario": usuario, "csrf_token": _token_csrf}


@app.route("/cadastro", methods=["GET", "POST"])
def cadastro():
    if usuario_atual():
        return redirect(url_for("perfil"))
    if request.method == "GET":
        return render_template("cadastro.html", senha_minima=SENHA_MINIMA, dados={})

    _conferir_csrf()
    if not LIMITE_CADASTRO.permitir(_origem()):
        return _muitos_pedidos()

    dados = request.form
    email = normalizar_email(dados.get("email"))
    try:
        validar_cadastro(email, dados.get("nome", ""), dados.get("senha", ""),
                         dados.get("confirmacao", ""))
        usuario = Usuario(
            id=secrets.token_hex(16), email=email, nome=dados["nome"].strip(),
            senha_hash=gerar_hash(dados["senha"]),
        )
        repositorio().criar_usuario(usuario)
    except ContaError as erro:
        flash(str(erro), "erro")
        return render_template("cadastro.html", senha_minima=SENHA_MINIMA,
                               dados={"email": email, "nome": dados.get("nome", "")}), 400

    _entrar(usuario)
    flash("Conta criada! Conte sobre o seu carro para o cálculo do combustível.", "sucesso")
    return redirect(url_for("perfil"))


def _entrar(usuario: Usuario) -> None:
    # Sessão nova a cada login: um cookie plantado antes não vira sessão logada.
    session.clear()
    session.permanent = True
    session["usuario_id"] = usuario.id
    g.usuario = usuario


@app.route("/entrar", methods=["GET", "POST"])
def entrar():
    proximo = _destino_seguro(request.values.get("proximo", ""))
    if usuario_atual():
        return redirect(proximo)
    if request.method == "GET":
        return render_template("entrar.html", proximo=proximo, email="")

    _conferir_csrf()
    email = normalizar_email(request.form.get("email"))
    if not LIMITE_LOGIN.permitir(_origem()):
        return _muitos_pedidos()

    usuario = repositorio().usuario_por_email(email)
    if not senha_confere(usuario, request.form.get("senha", "")):
        # Mesma mensagem para e-mail inexistente e senha errada: não revela
        # quem tem conta.
        flash("E-mail ou senha incorretos.", "erro")
        return render_template("entrar.html", proximo=proximo, email=email), 401

    _entrar(usuario)
    flash(f"Olá, {usuario.nome.split()[0]}!", "sucesso")
    return redirect(proximo)


@app.route("/sair", methods=["POST"])
def sair():
    _conferir_csrf()
    session.clear()
    flash("Você saiu da sua conta.", "aviso")
    return redirect(url_for("inicio"))


@app.route("/perfil", methods=["GET", "POST"])
def perfil():
    usuario = usuario_atual()
    if usuario is None:
        return redirect(url_for("entrar", proximo=url_for("perfil")))

    if request.method == "POST":
        _conferir_csrf()
        try:
            veiculo = ler_veiculo(
                request.form.get("combustivel", ""),
                request.form.get("preco_combustivel", ""),
                request.form.get("consumo_km_l", ""),
                nao_sei=bool(request.form.get("nao_sei")),
            )
        except ContaError as erro:
            flash(str(erro), "erro")
            return redirect(url_for("perfil"))

        nome = (request.form.get("nome") or "").strip()
        if nome:
            usuario.nome = nome
        usuario.combustivel = veiculo["combustivel"]
        usuario.preco_combustivel = veiculo["preco_combustivel"]
        usuario.consumo_km_l = veiculo["consumo_km_l"]
        repositorio().atualizar_usuario(usuario)
        flash("Dados do veículo salvos.", "sucesso")
        return redirect(url_for("perfil"))

    return render_template(
        "perfil.html",
        combustiveis=COMBUSTIVEIS,
        medias=CONSUMO_MEDIO_KM_L,
        preco_padrao=PRECO_COMBUSTIVEL_PADRAO,
    )


UNIDADES = {"solido": ("KG", "g"), "liquido": ("ML", "L")}


@app.route("/listas", methods=["GET", "POST"])
def listas():
    usuario = usuario_atual()
    if not usuario:
        return redirect(url_for("entrar", proximo=request.full_path.rstrip("?")))
    repo = repositorio()
    produto = request.values.get("produto", "")[:160]
    if request.method == "POST":
        _conferir_csrf()
        nome = request.form.get("nome", "").strip()
        if not 1 <= len(nome) <= 100:
            flash("Dê à lista um nome de até 100 caracteres.", "erro")
        else:
            id_lista = secrets.token_hex(16)
            repo.criar_lista(usuario.id, id_lista, nome)
            return redirect(url_for("lista_compras", id_lista=id_lista, q=produto) if produto else url_for("lista_compras", id_lista=id_lista))
    return render_template("listas.html", listas=repo.listas(usuario.id), produto=produto)


@app.route("/listas/<id_lista>", methods=["GET", "POST"])
def lista_compras(id_lista):
    usuario = usuario_atual()
    if not usuario:
        return redirect(url_for("entrar", proximo=request.path))
    repo = repositorio()
    lista = repo.obter_lista(usuario.id, id_lista)
    if lista is None:
        abort(404)
    catalogo = produtos_para_lista(repo.precos)
    consulta = request.args.get("q", "").strip()[:160]
    termo = normalizar(consulta)
    nomes = sorted(catalogo, key=normalizar)
    selecionado = next((nome for nome in nomes if normalizar(nome) == termo), None)
    resultados = [nome for nome in nomes if termo and
                  all(palavra in normalizar(nome) for palavra in termo.split())]

    if request.method == "POST":
        _conferir_csrf()
        selecionado = request.form.get("produto", "")
        if selecionado not in catalogo:
            abort(400)
        tipo = catalogo[selecionado]
        embalado = tipo == "unitario" or bool(extrair_embalagem(selecionado))
        unidade = "emb" if embalado else UNIDADES[tipo][0]
        texto = request.form.get("quantidade", "").strip().replace(",", ".")
        if embalado and not re.fullmatch(r"[0-9]{1,12}", texto):
            flash("Para embalagens, informe uma quantidade inteira.", "erro")
        elif not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,3})?", texto) or Decimal(texto) <= 0:
            flash("Informe uma quantidade positiva, com até três casas decimais.", "erro")
        else:
            if not repo.adicionar_item(usuario.id, id_lista, selecionado, tipo, Decimal(texto), unidade):
                abort(404)
            flash(f"{selecionado} adicionado à lista.", "sucesso")
            return redirect(url_for("lista_compras", id_lista=id_lista))

    return render_template("lista.html", nome=lista[0], itens=lista[1], id_lista=id_lista,
                           nomes=nomes, consulta=consulta, selecionado=selecionado,
                           resultados=resultados, embalado=bool(selecionado and (catalogo[selecionado] == "unitario" or extrair_embalagem(selecionado))),
                           medida=UNIDADES.get(catalogo.get(selecionado), (None,))[0])


@app.post("/listas/<id_lista>/excluir")
def excluir_lista(id_lista):
    usuario = usuario_atual()
    if not usuario:
        abort(401)
    _conferir_csrf()
    if request.form.get("confirmar") != "sim":
        abort(400)
    if not repositorio().excluir_lista(usuario.id, id_lista):
        abort(404)
    flash("Lista excluída.", "sucesso")
    return redirect(url_for("listas"))


@app.route("/listas/<id_lista>/<modo>", methods=["GET", "POST"])
def usar_lista(id_lista, modo):
    if modo not in ("comprar", "comparar", "conferir"):
        abort(404)
    usuario = usuario_atual()
    if not usuario:
        return redirect(url_for("entrar", proximo=request.path))
    repo = repositorio()
    lista = repo.obter_lista(usuario.id, id_lista)
    if lista is None:
        abort(404)
    itens = repo.itens_compra(usuario.id, id_lista)
    if request.method == "POST":
        _conferir_csrf()
    ctx = dict(modo=modo, id_lista=id_lista, nome=lista[0], itens=itens)

    if modo == "comprar" and request.method == "POST":
        id_item = request.form.get("item", "")
        atual = next((i for i in itens if str(i[0]) == id_item), None)
        if atual is None:
            abort(404)
        acao = request.form.get("acao")
        valor = None
        if acao == "quantidade":
            texto = request.form.get("quantidade", "").strip().replace(",", ".")
            padrao = r"[0-9]{1,12}" if atual[3] == "emb" else r"[0-9]{1,12}(?:\.[0-9]{1,3})?"
            if not re.fullmatch(padrao, texto) or Decimal(texto) <= 0:
                flash("Informe uma quantidade positiva na medida indicada.", "erro")
                return redirect(request.path)
            valor = Decimal(texto)
        elif acao == "marcar":
            valor = request.form.get("comprado") == "1"
        elif acao != "remover":
            abort(400)
        if not repo.mudar_item(usuario.id, id_lista, id_item, acao, valor):
            abort(404)
        return redirect(request.path)

    if modo == "comparar":
        ctx["minhas_listas"] = repo.listas(usuario.id)
        origem = None
        if request.form.get("lat") or request.form.get("lon"):
            try:
                lat, lon = float(request.form["lat"]), float(request.form["lon"])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError
                origem = lat, lon
            except (KeyError, ValueError):
                abort(400)
        locais = {p.cnpj: (p.latitude,p.longitude) for p in _mercados_com_precos(repo)}
        preco = usuario.preco_combustivel or PRECO_COMBUSTIVEL_PADRAO
        janela = request.form.get("dias", "0")
        if janela not in {"0", "7", "30", "90"}:
            abort(400)
        limite = repo.orcamento(usuario.id, id_lista)
        if "orcamento" in request.form:
            texto = request.form["orcamento"].strip().replace(",", ".")
            if texto and not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", texto):
                flash("Informe um orçamento válido em reais, com até duas casas decimais.", "erro")
                return redirect(request.full_path.rstrip("?"))
            novo = Decimal(texto) if texto else None
            if (Decimal(str(limite)) if limite is not None else None) != novo:
                repo.salvar_orcamento(usuario.id, id_lista, novo)
            limite = novo
        opcoes = compras.comparar_lista(compras.plano(itens), repo.precos, locais, origem,
                                       usuario.consumo_efetivo, preco, dias=int(janela)) if itens else []
        if request.form.get("salvar"):
            escolha = next((m for m in opcoes if m["cnpj"] == request.form["salvar"]), None)
            if escolha is None or not escolha["cobertura"]:
                abort(400)
            repo.guardar_previsao(usuario.id, id_lista, escolha)
            flash("Estimativa guardada para conferir com o cupom.", "sucesso")
            return redirect(url_for("usar_lista", id_lista=id_lista, modo="comprar"))
        completas = [m for m in opcoes if m["total"] is not None]
        ctx.update(opcoes=opcoes, origem=origem, preco=preco, consumo=usuario.consumo_efetivo,
                   completas=completas, locais=locais, dias=janela,
                   orcamento=float(limite) if limite is not None else None)

    if modo == "conferir":
        notas = repo.notas_compra(usuario.id)
        previsao = repo.previsao(usuario.id, id_lista)
        ctx.update(notas=notas, previsao=previsao)
        chave = request.form.get("nota")
        pendente = session.get("nota_conferencia")
        if not chave and pendente and pendente[0] == id_lista:
            chave = pendente[1]
        ctx["chave_selecionada"] = chave
        if chave:
            cupom = repo.detalhes_nota(usuario.id, chave)
            if cupom is None:
                abort(404)
            linhas = previsao["itens"] if previsao else compras.plano(itens)
            encontrados, extras = compras.conferir(linhas, cupom)
            total = cupom["valor_total"] or sum(i["valor_total"] for i in cupom["itens"])
            ctx.update(cupom=cupom, encontrados=encontrados, extras=extras, total_pago=total)
    return render_template("usar_lista.html", **ctx)


@app.post("/meus-cupons/repetir")
def repetir_compra():
    usuario = usuario_atual()
    if not usuario:
        abort(401)
    _conferir_csrf()
    repo = repositorio()
    cupom = repo.detalhes_nota(usuario.id, request.form.get("nota", ""))
    if cupom is None:
        abort(404)
    try:
        itens = compras.itens_do_cupom(cupom)
    except ValueError as exc:
        flash(f"Não foi possível repetir este cupom. {exc}", "erro")
        return redirect(url_for("meus_cupons"))
    if not itens:
        flash("Este cupom não contém itens para repetir.", "aviso")
        return redirect(url_for("meus_cupons"))
    id_lista = secrets.token_hex(16)
    data = datetime.fromisoformat(cupom["emitido_em"]).strftime("%d/%m/%Y")
    nome = f"Compra de {data} · {cupom['estabelecimento']['nome']}"[:100]
    repo.repetir_lista(usuario.id, id_lista, nome, itens)
    return redirect(url_for("lista_compras", id_lista=id_lista))


@app.get("/meus-cupons")
def meus_cupons():
    usuario = usuario_atual()
    if not usuario:
        return redirect(url_for("entrar", proximo=request.path))
    return render_template("meus_cupons.html", cupons=repositorio().historico(usuario.id))


@app.teardown_appcontext
def fechar_repositorio(_erro=None):
    """Devolve a conexão ao pooler: sem isto cada requisição vazaria uma."""
    repo = g.pop("repo", None)
    fechar = getattr(repo, "fechar", None)
    try:
        if fechar:
            fechar()
    finally:
        trava = g.pop('trava_base', None)
        if trava:
            trava.release()


@app.template_filter("reais")
def filtro_reais(valor) -> str:
    """Formata um número no padrão brasileiro: 1.234,56."""
    try:
        return f"{float(valor):,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    except (TypeError, ValueError):
        return "—"


@app.template_filter("data")
def filtro_data(valor) -> str:
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y")
    return "—"


@app.template_filter("qtd")
def filtro_qtd(valor) -> str:
    """
    Formata a quantidade no padrão brasileiro.

    Uma unidade inteira vira "1" (e não "1,000", que se leria como mil); um peso
    fracionado vira "1,406", com vírgula decimal e sem zeros sobrando.
    """
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return "—"
    if numero == int(numero):
        return str(int(numero))
    return f"{numero:.3f}".rstrip("0").rstrip(".").replace(".", ",")


# --------------------------------------------------------------------------
# Páginas
# --------------------------------------------------------------------------

@app.context_processor
def contexto_global():
    """A região importada aparece no topo de todas as telas."""
    return {"area_atual": CacheMapa(MAPA).area or "Goiânia"}


# --------------------------------------------------------------------------
# Preços: painel, mercado, produto, categorias e busca
# --------------------------------------------------------------------------

# Mercados com menos itens da cesta que isto ficam fora do ranking: com um ou
# dois itens, o "custo da cesta" seria quase todo estimado pela região.
MINIMO_ITENS_RANKING = 3


def _nome_do_ponto(local) -> str:
    """
    Nome de um ponto do mapa para exibir.

    Do OpenStreetMap vem o nome da fachada ("Carrefour Sudoeste"); de um ponto
    localizado pelo cupom, a razão social, que precisa de limpeza.
    """
    if local.fonte == "cupom":
        return nome_amigavel(local.nome)
    return local.nome[:1].upper() + local.nome[1:]


def _nomes_mercados(repo) -> dict[str, str]:
    """
    CNPJ -> nome para exibir.

    O nome do mapa ("Carrefour Sudoeste") quando o CNPJ tem um só ponto no
    mapa; senão a razão social do cupom, limpa ("Carrefour").
    """
    pontos: dict[str, set[str]] = {}
    for local in _mercados_com_precos(repo):
        pontos.setdefault(local.cnpj, set()).add(_nome_do_ponto(local))
    nomes = {cnpj: nome_amigavel(razao) for cnpj, razao in repo.estabelecimentos().items()}
    for cnpj, conjunto in pontos.items():
        if len(conjunto) == 1:
            nomes[cnpj] = next(iter(conjunto))
    return nomes


def _ranking_justo(repo, nomes: dict[str, str]) -> dict:
    """Ranking da cesta sobre os mesmos itens para todos (ver cesta_comparavel)."""
    custos = montar_ranking(repo.precos, cobertura_minima=0.0).estabelecimentos
    elegiveis = [c for c in custos if c.itens_encontrados >= MINIMO_ITENS_RANKING]
    comparavel = cesta_comparavel(elegiveis)
    linhas = sorted((
        {
            "cnpj": c.cnpj,
            "nome": nomes.get(c.cnpj, c.nome),
            "custo": comparavel.custos[c.cnpj],
            "itens": c.itens_encontrados,
            "estimados": comparavel.estimados.get(c.cnpj, 0),
            "dias": c.dias_desde_atualizacao,
        } for c in elegiveis
    ), key=lambda l: l["custo"])
    economia = round(linhas[-1]["custo"] - linhas[0]["custo"], 2) if len(linhas) > 1 else 0
    return {
        "linhas": linhas,
        "fora": len(custos) - len(elegiveis),
        "itens": [nome_do_item(i) for i in comparavel.itens],
        "metodo": comparavel.metodo,
        "economia": economia,
        "economia_pct": round(100 * economia / linhas[-1]["custo"], 1) if economia else 0,
    }


@app.route("/precos")
def precos():
    """Painel: ranking da cesta, categorias e atalhos."""
    repo = repositorio()
    nomes = _nomes_mercados(repo) if len(repo) else {}

    return render_template(
        "precos.html",
        ranking=_ranking_justo(repo, nomes) if len(repo) else None,
        total_precos=len(repo),
        estabelecimentos=len(repo.estabelecimentos()),
        categorias=repo.categorias_cobertas(),
        nome_categoria=nome_da_categoria,
        itens_cobertos=len(repo.itens_cobertos()),
        total_itens_cesta=len(CESTA_BASICA),
        minimo_itens=MINIMO_ITENS_RANKING,
    )


@app.route("/mercado/<cnpj>")
def mercado(cnpj: str):
    """Tudo de um mercado: onde fica, a cesta e os produtos por categoria."""
    repo = repositorio()
    precos_aqui = repo.por_estabelecimento(cnpj)
    if not precos_aqui:
        abort(404)

    nomes = _nomes_mercados(repo)
    # Agrupa a base inteira para cada produto daqui saber se está mais barato
    # em outro lugar.
    produtos_aqui = [p for p in agrupar_produtos(repo.precos, nomes)
                     if any(o.cnpj == cnpj for o in p.ofertas)]
    por_categoria: dict[str, list] = {}
    for produto in produtos_aqui:
        por_categoria.setdefault(produto.categoria, []).append(produto)

    pontos = [l for l in _mercados_com_precos(repo) if l.cnpj == cnpj]
    custo = next((c for c in montar_ranking(repo.precos, cobertura_minima=0.0).estabelecimentos
                  if c.cnpj == cnpj), None)
    registro = repo.registro_estabelecimentos.get(cnpj)

    return render_template(
        "mercado.html",
        cnpj=cnpj,
        nome=nomes.get(cnpj, cnpj),
        endereco=(pontos[0].endereco if pontos else "") or (registro.endereco if registro else ""),
        pontos=pontos,
        custo=custo,
        total_itens_cesta=len(CESTA_BASICA),
        por_categoria=dict(sorted(por_categoria.items(),
                                  key=lambda kv: nome_da_categoria(kv[0]))),
        total_produtos=len(produtos_aqui),
        nome_categoria=nome_da_categoria,
        ultima=max(p.observado_em.replace(tzinfo=None) for p in precos_aqui),
    )


@app.route("/produto")
def produto():
    """Um produto em todos os mercados, do mais barato ao mais caro."""
    chave = (request.args.get("p") or "").strip()
    repo = repositorio()
    nomes = _nomes_mercados(repo)
    achado = produto_por_chave(repo.precos, chave, nomes) if chave else None
    if achado is None:
        abort(404)

    # Itens da cesta: outras marcas do mesmo item, para comparar de verdade
    # ("arroz" e não só "ARROZ TIO JOAO 5KG").
    similares = []
    if achado.item_cesta:
        similares = [p for p in agrupar_produtos(repo.por_item(achado.item_cesta), nomes)
                     if p.chave != achado.chave]
        similares.sort(key=lambda p: p.menor)

    return render_template(
        "produto.html",
        produto=achado,
        similares=similares[:10],
        nome_item=nome_do_item(achado.item_cesta) if achado.item_cesta else None,
        nome_categoria=nome_da_categoria,
    )


def _por_no_mapa(repo, cnpj: str) -> None:
    """
    Mercado novo entra no mapa na hora em que o primeiro cupom dele é gravado.

    Antes isso dependia de rodar "cli.py localizar" à mão, e mercados com
    preço ficavam de fora do mapa e do "vale a pena ir?". É melhor esforço:
    se o serviço de CNPJ ou de endereço falhar, o cupom continua gravado.
    """
    estabelecimento = repo.registro_estabelecimentos.get(cnpj)
    if estabelecimento is None or estabelecimento.localizado:
        return
    try:
        if localizar_estabelecimento(repo, estabelecimento):
            repo.salvar()
    except Exception as erro:   # rede, serviço fora do ar, resposta estranha
        app.logger.warning("Não consegui localizar o mercado %s: %s", cnpj, erro)


def _voltar_a_conferencia(cupom):
    id_lista = request.form.get("lista_origem")
    usuario = usuario_atual()
    if id_lista and usuario and repositorio().obter_lista(usuario.id, id_lista):
        session["nota_conferencia"] = [id_lista, cupom.chave]
        return redirect(url_for("usar_lista", id_lista=id_lista, modo="conferir"))


def _registrar_envio(repo, cupom):
    usuario = usuario_atual()
    if usuario:
        return repo.registrar_do_usuario(cupom, usuario.id)
    return repo.registrar_cupom(cupom)


@app.before_request
def proteger_envio_da_conta():
    if request.method == "POST" and request.endpoint in {"enviar", "confirmar"} and usuario_atual():
        _conferir_csrf()


@app.after_request
def proteger_paginas_pessoais(resposta):
    if session.get("usuario_id") or request.endpoint in {
        "listas", "lista_compras", "meus_cupons", "perfil", "entrar", "cadastro", "sair"
    }:
        resposta.cache_control.no_store = True
    return resposta


@app.route("/enviar", methods=["GET", "POST"])
def enviar():
    """Recebe a foto do cupom (ou a URL do QR) e mostra os itens para conferência."""
    if request.method == "GET":
        return render_template("enviar.html", lista_origem=request.args.get("lista", ""))


    if not LIMITE_ENVIOS.permitir(_origem()):
        return _muitos_pedidos()

    url_qrcode = (request.form.get("url") or "").strip()
    # Modo caixa: grava sem a tela de conferência e volta para a câmera.
    direto = request.form.get("direto") == "1"
    volta = url_for("enviar", continuar=1) if direto else url_for("enviar")
    # Dois inputs (câmera e galeria) compartilham name="foto"; pega o preenchido.
    foto = next((f for f in request.files.getlist("foto") if f and f.filename), None)

    try:
        if not url_qrcode and foto and foto.filename:
            sufixo = ".jpg"
            with tempfile.NamedTemporaryFile(suffix=sufixo, delete=False) as arquivo:
                caminho = arquivo.name
            try:
                foto.save(caminho)
                url_qrcode = ler_de_imagem(caminho)
            except QRCodeInvalidoError:
                # A leitura principal é no navegador; esta é só reserva. No
                # servidor da Vercel o OpenCV nem está instalado, então aqui a
                # falha é esperada. Em vez de vazar "instale o OpenCV", orienta
                # o usuário a mandar uma foto melhor ou colar a URL do QR.
                flash(
                    "Não consegui ler o QR Code da foto. Tente uma foto mais "
                    "nítida, com o código do rodapé inteiro e bem visível, ou "
                    "cole a URL do QR Code.",
                    "erro",
                )
                return redirect(url_for("enviar"))
            finally:
                Path(caminho).unlink(missing_ok=True)

        if not url_qrcode:
            flash("Envie a foto do cupom ou cole a URL do QR Code.", "erro")
            return redirect(url_for("enviar"))

        qr = interpretar_url(url_qrcode)
    except QRCodeInvalidoError as erro:
        flash(f"Não consegui ler o cupom: {erro}", "erro")
        return redirect(volta)

    repo = repositorio()
    if not usuario_atual() and repo.ja_processado(qr.chave):
        flash("Este cupom já está na base.", "aviso")
        return redirect(volta if direto else url_for("precos"))

    try:
        cupom = sefaz.consultar_por_qrcode(qr.url_consulta, qr.chave)
    except sefaz.ConsultaSEFAZError as erro:
        app.logger.warning("Consulta à SEFAZ falhou (chave %s): %s", qr.chave, erro)
        flash(f"A SEFAZ não devolveu a nota: {erro}", "erro")
        return redirect(volta)

    try:
        validar_cupom(cupom)
    except CupomInvalidoError as erro:
        app.logger.warning("Cupom recusado na validação (chave %s): %s", qr.chave, erro)
        flash(f"Este cupom veio com dados incoerentes e não pode entrar na base: {erro}.", "erro")
        return redirect(volta)

    if direto:
        # Mesmas garantias da conferência: a nota veio do portal oficial
        # (interpretar_url) e passou na validação; só pula o "está correto?".
        if not LIMITE_CONFIRMACOES.permitir(_origem()):
            return _muitos_pedidos()
        gravados = _registrar_envio(repo, cupom)
        repo.salvar()
        retorno = _voltar_a_conferencia(cupom)
        if retorno:
            if gravados:
                _por_no_mapa(repo, cupom.estabelecimento.cnpj)
            return retorno
        if not gravados:
            flash("Cupom já registrado. Você pode consultá-lo em Meus cupons." if usuario_atual()
                  else "Este cupom já está na base.", "aviso")
            return redirect(volta)
        _por_no_mapa(repo, cupom.estabelecimento.cnpj)
        flash(f"{gravados} produtos de {nome_amigavel(cupom.estabelecimento.nome)} "
              "adicionados. Pode ler o próximo!", "sucesso")
        return redirect(volta)

    # Renderiza a conferência na mesma requisição: sem redirect, sem estado.
    return render_template("conferir.html", **contexto_conferencia(cupom))


def contexto_conferencia(cupom) -> dict:
    """Monta o que a tela de conferência precisa, incluindo o cupom assinado."""
    linhas = []
    for item in cupom.itens:
        classificacao = classificar(item.descricao)
        linhas.append({
            "item": item,
            "categoria": nome_da_categoria(categorizar(item.descricao)),
            "cesta": nome_do_item(classificacao.item) if classificacao.item else None,
        })

    return {
        "cupom": cupom,
        "linhas": linhas,
        "da_cesta": sum(1 for linha in linhas if linha["cesta"]),
        "token": empacotar_cupom(cupom),
    }


@app.route("/confirmar", methods=["POST"])
def confirmar():
    """Grava na base colaborativa o cupom que o usuário confirmou."""
    if not LIMITE_CONFIRMACOES.permitir(_origem()):
        return _muitos_pedidos()

    cupom = desempacotar_cupom(request.form.get("cupom", ""))
    if cupom is None:
        flash(
            "A conferência expirou ou os dados foram alterados. "
            "Envie o cupom de novo.",
            "aviso",
        )
        return redirect(url_for("enviar"))

    # Segunda barreira: o token pode ter sido gerado antes de uma regra nova.
    try:
        validar_cupom(cupom)
    except CupomInvalidoError as erro:
        flash(f"Este cupom veio com dados incoerentes e não pode entrar na base: {erro}.", "erro")
        return redirect(url_for("enviar"))

    repo = repositorio()
    if not usuario_atual() and repo.ja_processado(cupom.chave):
        flash("Este cupom já está na base.", "aviso")
        return redirect(url_for("precos"))
    gravados = _registrar_envio(repo, cupom)
    repo.salvar()
    retorno = _voltar_a_conferencia(cupom)
    if retorno:
        if gravados:
            _por_no_mapa(repo, cupom.estabelecimento.cnpj)
        return retorno
    if not gravados:
        flash("Cupom já registrado.", "aviso")
        return redirect(url_for("meus_cupons" if usuario_atual() else "precos"))
    _por_no_mapa(repo, cupom.estabelecimento.cnpj)

    flash(f"{gravados} produtos adicionados à base. Obrigado por contribuir!", "sucesso")
    return redirect(url_for("precos"))


@app.route("/produtos")
def produtos():
    """Busca livre e comparação de preços entre estabelecimentos."""
    termo = (request.args.get("q") or "").strip()
    repo = repositorio()

    achados = []
    if termo:
        # Uma linha por produto (não por cupom), do menor preço ao maior.
        achados = agrupar_produtos(repo.buscar_produto(termo), _nomes_mercados(repo))
        achados.sort(key=lambda p: p.menor)

    return render_template("produtos.html", termo=termo, achados=achados)


@app.route("/categorias")
@app.route("/categorias/<categoria>")
def categorias(categoria: str | None = None):
    """Navegação por categoria: todos os produtos, não só a cesta."""
    repo = repositorio()
    contagem = repo.categorias_cobertas()

    achados = []
    if categoria and categoria in todas_as_categorias():
        achados = agrupar_produtos(repo.por_categoria(categoria), _nomes_mercados(repo))

    return render_template(
        "categorias.html",
        contagem=contagem,
        nome_categoria=nome_da_categoria,
        categoria=categoria,
        nome_atual=nome_da_categoria(categoria) if categoria else None,
        achados=achados,
    )


@app.route("/cesta")
def cesta():
    """Detalhe do indicador oficial: matriz de preços e estatística por item."""
    repo = repositorio()
    matriz = matriz_precos(repo.precos_da_cesta)

    itens = []
    total_cesta = 0.0
    itens_com_preco = 0

    for chave_item in CESTA_BASICA:
        dados = estatisticas_do_item(repo.precos, chave_item)
        quantidade = CESTA_BASICA[chave_item][1]
        dados["quantidade"] = quantidade
        dados["unidade"] = CESTA_BASICA[chave_item][2]

        # Subtotal pelo preço da coleta mais recente: é o que o consumidor
        # pagaria hoje, e não uma média que arrasta valores antigos.
        if dados["n"] > 0:
            dados["subtotal"] = round(dados["preco_recente"] * quantidade, 2)
            dados["subtotal_minimo"] = round(dados["minimo"] * quantidade, 2)
            total_cesta += dados["subtotal"]
            itens_com_preco += 1
        else:
            dados["subtotal"] = None
            dados["subtotal_minimo"] = None

        itens.append(dados)

    total_minimo = sum(i["subtotal_minimo"] or 0 for i in itens)

    return render_template(
        "cesta.html",
        itens=itens,
        total_cesta=round(total_cesta, 2),
        total_minimo=round(total_minimo, 2),
        itens_com_preco=itens_com_preco,
        total_itens_cesta=len(CESTA_BASICA),
        matriz=matriz,
        estabelecimentos=repo.estabelecimentos(),
        nome_item=nome_do_item,
    )


# --------------------------------------------------------------------------
# Mapa (OpenStreetMap)
# --------------------------------------------------------------------------

def _mercados_com_precos(repo, cache=None) -> list:
    """
    Os mercados que aparecem no mapa: com preços na base e com posição.

    Única fonte para o mapa E para o "vale a pena ir?".

    A posição vem SÓ do endereço oficial do CNPJ (localizar_estabelecimento).
    Antes, um ponto do OpenStreetMap era dado como o mercado do cupom quando
    os nomes tinham uma palavra em comum: o CNPJ do Pão de Açúcar foi parar
    num ponto chamado "Itaóca Distribuição", o do Assaí numa "Distribuidora"
    qualquer, e os 7 mercados casados assim estavam no lugar errado.
    """
    return [local for local in locais_dos_estabelecimentos(repo) if local.cnpj]


@app.route("/")
@app.route("/mapa")
def inicio():
    """Mapa dos mercados da região, destacando os que já têm preços."""
    cache = CacheMapa(MAPA)
    repo = repositorio()
    com_precos = _mercados_com_precos(repo, cache)
    # Valores por mercado, para mostrar de forma discreta no mapa e no cartão.
    # cobertura_minima=0.0 para incluir mesmo quem tem poucos itens da cesta.
    custos = {c.cnpj: c for c in montar_ranking(repo.precos, cobertura_minima=0.0).estabelecimentos}
    precos_por_cnpj: dict[str, int] = {}
    ultima_coleta = {}
    for p in repo.precos:
        dia = p.observado_em.date()
        ultima_coleta[p.cnpj] = max(ultima_coleta.get(p.cnpj, dia), dia)
        precos_por_cnpj[p.cnpj] = precos_por_cnpj.get(p.cnpj, 0) + 1

    def valores(cnpj: str) -> dict:
        c = custos.get(cnpj)
        return {
            "cesta": round(c.custo_total, 2) if c and c.custo_total > 0 else None,
            "itens_cesta": c.itens_encontrados if c else 0,
            "n_precos": precos_por_cnpj.get(cnpj, 0),
            "ultima_coleta": ultima_coleta[cnpj].strftime("%d/%m/%Y") if cnpj in ultima_coleta else None,
        }

    locais = [{
        "nome": _nome_do_ponto(local),
        "latitude": local.latitude,
        "longitude": local.longitude,
        "tipo": local.tipo,
        "tipo_legivel": local.tipo_legivel,
        "endereco": local.endereco,
        "cnpj": local.cnpj,
        "fonte": local.fonte,
        "precisao": local.precisao,
        **(valores(local.cnpj) if local.cnpj else {}),
    } for local in com_precos]

    locais = [local for local in locais if local.get("n_precos")]

    centro = list(cache.centro) if cache.centro else None
    if centro is None and locais:
        centro = [locais[0]["latitude"], locais[0]["longitude"]]
    if centro is None:
        centro = [-15.79, -47.88]   # centro do Brasil, quando não há nada

    return render_template(
        "mapa.html",
        cache=cache,
        total_locais=len(locais),
        locais=locais,
        centro=centro,
    )


@app.get("/mapa/cadastros")
def mercados_cadastrados():
    termo = request.args.get("q", "").strip()[:120]
    busca = normalizar(termo)
    digitos = re.sub(r"[^0-9]", "", termo)
    locais = [f for f in cadastro_goiania() if
              busca in normalizar(f["nome"] + " " + f["endereco"]) or
              (digitos and not re.search(r"[a-zA-Z]", termo) and digitos in f["cnpj"])]
    por_pagina = 40
    paginas = max(1, (len(locais) + por_pagina - 1) // por_pagina)
    pagina = min(paginas, max(1, request.args.get("pagina", 1, type=int)))
    inicio = (pagina - 1) * por_pagina
    return render_template("cadastros.html", locais=locais[inicio:inicio + por_pagina],
                           total=len(locais), pagina=pagina, paginas=paginas, termo=termo)


@app.route("/api/qr", methods=["POST"])
def api_qr():
    """
    Confere o QR lido pela câmera ANTES de enviar: formato, chave e portal
    oficial da SEFAZ. É instantâneo (sem rede), então a câmera pode recusar
    um QR qualquer na hora e continuar lendo, sem sair da tela.
    """
    dados = request.get_json(silent=True)
    url = dados.get("url") if isinstance(dados, dict) else None
    if not isinstance(url, str):
        return jsonify({"ok": False, "erro": "Informe a URL do QR Code."}), 400
    url = url.strip()
    try:
        qr = interpretar_url(url)
    except QRCodeInvalidoError as erro:
        return jsonify({"ok": False, "erro": str(erro)})
    return jsonify({
        "ok": True,
        "chave": qr.chave,
        "ja_na_base": not usuario_atual() and repositorio().ja_processado(qr.chave),
    })


@app.route("/comparar", methods=["GET", "POST"])
def comparar():
    """
    Lista de mercados do mais ao menos em conta (cesta + combustível).

    Tela própria, e não um painel sobre o mapa: com dezenas de mercados, o
    usuário precisa ver nome, endereço e um "ver no mapa" de cada um.
    """
    usuario = usuario_atual()
    escolha = request.args.get("lista", "")
    if escolha:
        if not usuario:
            return redirect(url_for("entrar", proximo=request.full_path))
        return usar_lista(escolha, "comparar")
    return render_template(
        "comparar.html", minhas_listas=repositorio().listas(usuario.id) if usuario else [],
        perfil_json=json.dumps(
            usuario.preferencias(PRECO_COMBUSTIVEL_PADRAO) if usuario else None
        ),
        consumo_padrao=CONSUMO_PADRAO_KM_L,
        preco_padrao=PRECO_COMBUSTIVEL_PADRAO,
    )


@app.route("/api/viabilidade")
def api_viabilidade():
    """
    Responde "vale a pena ir até lá?" a partir da posição do usuário.

    Recebe a posição por parâmetro e não a armazena em lugar nenhum: ela existe
    apenas durante o cálculo desta requisição.
    """
    try:
        origem = (float(request.args["lat"]), float(request.args["lon"]))
    except (KeyError, ValueError):
        return jsonify({"erro": "Informe lat e lon."}), 400

    try:
        consumo = float(request.args.get("consumo", CONSUMO_PADRAO_KM_L))
        preco = float(request.args.get("preco", PRECO_COMBUSTIVEL_PADRAO))
    except ValueError:
        return jsonify({"erro": "Consumo e preço devem ser números."}), 400
    if consumo <= 0:
        return jsonify({"erro": "O consumo deve ser maior que zero."}), 400

    repo = repositorio()
    custos = {c.cnpj: c for c in montar_ranking(repo.precos, cobertura_minima=0.0).estabelecimentos}
    # Os mesmos pontos que o mapa mostra (cupom + OpenStreetMap).
    locais = [l for l in _mercados_com_precos(repo)
              if l.cnpj in custos and custos[l.cnpj].custo_total > 0]
    # Todos comparados sobre os mesmos itens: senão quem tem menos itens
    # registrados parece mais barato só por isso.
    comparavel = cesta_comparavel(list({l.cnpj: custos[l.cnpj] for l in locais}.values()))

    candidatos = [
        (local.nome, local.cnpj, comparavel.custos[local.cnpj],
         (local.latitude, local.longitude))
        for local in locais
    ]

    if not candidatos:
        return jsonify({
            "resultados": [],
            "aviso": "Ainda não há mercado com preços suficientes para comparar.",
        })

    # Roteamento real só até 8 mercados, para não abusar do serviço gratuito.
    avaliacoes = avaliar(origem, candidatos, consumo, preco, usar_ruas=len(candidatos) <= 8)

    enderecos = {(l.cnpj, l.latitude, l.longitude): l.endereco for l in locais}
    resultados = [{
        "nome": v.nome,
        "cnpj": v.cnpj,
        "endereco": enderecos.get((v.cnpj, *v.destino), "") if v.destino else "",
        "custo_compra": v.custo_compra,
        "distancia_km": v.distancia_km,
        "duracao_min": v.trajeto.duracao_min,
        "custo_combustivel": v.custo_combustivel,
        "custo_total": v.custo_total,
        "rota_real": v.trajeto.metodo == "ruas",
        "itens_estimados": comparavel.estimados.get(v.cnpj, 0),
        # Uma rede pode ter várias lojas com o mesmo CNPJ: a posição identifica
        # a loja exata do cartão.
        "latitude": v.destino[0] if v.destino else None,
        "longitude": v.destino[1] if v.destino else None,
    } for v in avaliacoes]

    mais_perto = min(avaliacoes, key=lambda v: v.distancia_km)
    melhor = avaliacoes[0]
    comparacao = None
    if melhor.cnpj != mais_perto.cnpj:
        comparacao = compensa_ir(mais_perto, melhor)
        comparacao["mais_perto"] = mais_perto.nome
        comparacao["alternativa"] = melhor.nome

    return jsonify({
        "resultados": resultados,
        "comparacao": comparacao,
        "itens_comparados": len(comparavel.itens),
        "nomes_itens": [nome_do_item(i) for i in comparavel.itens],
        "metodo": comparavel.metodo,
    })


@app.route("/api/rota")
def api_rota():
    """
    Traça a rota de carro entre dois pontos.

    Devolve os pontos do caminho para desenhar no mapa, além de distância,
    tempo e custo em combustível. A origem vem do aparelho e não é guardada.
    """
    try:
        origem = (float(request.args["de_lat"]), float(request.args["de_lon"]))
        destino = (float(request.args["para_lat"]), float(request.args["para_lon"]))
    except (KeyError, ValueError):
        return jsonify({"erro": "Informe de_lat, de_lon, para_lat e para_lon."}), 400

    try:
        consumo = float(request.args.get("consumo", CONSUMO_PADRAO_KM_L))
        preco = float(request.args.get("preco", PRECO_COMBUSTIVEL_PADRAO))
    except ValueError:
        return jsonify({"erro": "Consumo e preço devem ser números."}), 400
    if consumo <= 0:
        return jsonify({"erro": "O consumo deve ser maior que zero."}), 400

    trajeto = calcular_trajeto(origem, destino, com_desenho=True)

    return jsonify({
        "distancia_km": trajeto.distancia_km,
        "duracao_min": trajeto.duracao_min,
        "ida_e_volta_km": trajeto.ida_e_volta_km,
        "custo_combustivel": custo_do_trajeto(trajeto.distancia_km, consumo, preco),
        "rota_real": trajeto.metodo == "ruas",
        "pontos": trajeto.geometria or [],
    })


@app.route("/mapa/importar", methods=["POST"])
def importar_mapa():
    """Baixa os mercados de uma região do OpenStreetMap."""
    area = (request.form.get("area") or "").strip()
    if not area:
        flash("Informe a região a importar.", "erro")
        return redirect(url_for("inicio"))

    try:
        cache = importar_area(area, MAPA, estabelecimentos=repositorio().estabelecimentos())
    except MapaError as erro:
        flash(str(erro), "erro")
        return redirect(url_for("inicio"))

    casados = sum(1 for local in cache.locais if local.cnpj)
    flash(
        f"{len(cache.locais)} mercados importados de {area}. "
        f"{casados} já têm preços na base.",
        "sucesso",
    )
    return redirect(url_for("inicio"))


# --------------------------------------------------------------------------
# PWA
# --------------------------------------------------------------------------

@app.route("/mapa/localizar", methods=["POST"])
def localizar_mercados():
    """
    Geocodifica os mercados da base que ainda não estão no mapa.

    Com ?cnpj=..., refaz a localização daquele mercado mesmo que ele já tenha
    posição: serve para corrigir um ponto errado depois que a busca melhora.
    Um por vez cabe folgado no tempo máximo da função.
    """
    repo = repositorio()
    cnpj = "".join(c for c in request.args.get("cnpj", "") if c.isdigit())
    if cnpj:
        estabelecimento = repo.registro_estabelecimentos.get(cnpj)
        if estabelecimento is None:
            abort(404)
        try:
            achou = localizar_estabelecimento(repo, estabelecimento)
        except MapaError as erro:
            flash(str(erro), "erro")
            return redirect(url_for("inicio"))
        if achou:
            repo.salvar()
            from tabao import mapa as _mapa
            aviso_google = (f" Google: {_mapa.diagnostico_google}."
                            if _mapa.ultima_fonte != "Google" and _mapa.diagnostico_google else "")
            flash(f"{estabelecimento.nome} relocalizado ({estabelecimento.precisao}, "
                  f"via {_mapa.ultima_fonte or '?'}).{aviso_google}", "sucesso")
        else:
            flash(f"Não consegui localizar {estabelecimento.nome}.", "aviso")
        return redirect(url_for("inicio"))

    pendentes = len(repo.estabelecimentos_sem_local())

    if not pendentes:
        flash("Todos os mercados com preços já estão localizados.", "aviso")
        return redirect(url_for("inicio"))

    try:
        localizados = localizar_estabelecimentos(repo)
    except MapaError as erro:
        flash(str(erro), "erro")
        return redirect(url_for("inicio"))

    if localizados:
        flash(f"{localizados} de {pendentes} mercados localizados no mapa.", "sucesso")
    else:
        flash(
            "Nenhum endereço foi reconhecido pelo OpenStreetMap. "
            "Endereços de cupom costumam vir abreviados.",
            "aviso",
        )
    return redirect(url_for("inicio"))


@app.route("/sw.js")
def serviceworker():
    """
    Servido da raiz de propósito: um service worker só controla páginas que
    estejam no seu diretório ou abaixo dele. Em /static/sw.js ele controlaria
    apenas /static/.
    """
    resposta = send_from_directory(app.static_folder, "sw.js")
    resposta.headers["Content-Type"] = "application/javascript"
    resposta.headers["Service-Worker-Allowed"] = "/"
    resposta.headers["Cache-Control"] = "no-cache"
    return resposta


@app.route("/offline")
def offline():
    """Tela mostrada quando o aparelho está sem internet e a página não está em cache."""
    return render_template("offline.html")


@app.errorhandler(413)
def arquivo_grande(_erro):
    flash("A foto passou de 16 MB. Tente uma imagem menor.", "erro")
    return redirect(url_for("enviar"))


@app.errorhandler(BancoError)
def banco_indisponivel(erro):
    """Banco fora do ar vira uma página explicativa, não um erro 500 cru."""
    app.logger.error("Banco indisponível: %s", erro)
    return render_template(
        "erro.html",
        titulo="Base de preços indisponível",
        mensagem="Não consegui falar com o banco de dados agora. "
                 "Tente de novo em alguns instantes.",
    ), 503


@app.errorhandler(404)
def nao_encontrado(_erro):
    return render_template(
        "erro.html",
        titulo="Página não encontrada",
        mensagem="O endereço que você abriu não existe no TáBão.",
    ), 404


@app.errorhandler(500)
def erro_interno(erro):
    """Rede de segurança: qualquer falha não prevista ganha uma página amigável."""
    app.logger.exception("Erro não tratado: %s", getattr(erro, "original_exception", erro))
    return render_template(
        "erro.html",
        titulo="Algo deu errado",
        mensagem="Tivemos um problema inesperado. Nada que você enviou foi "
                 "gravado pela metade; tente de novo.",
    ), 500


if __name__ == "__main__":
    # Em produção quem serve é o gunicorn (ver Procfile); isto é só o modo local.
    porta = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "1") == "1"
    app.run(host="0.0.0.0", port=porta, debug=debug)
