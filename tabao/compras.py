from collections import defaultdict
from decimal import Decimal, ROUND_CEILING

from .catalogo import agrupar_produtos
from .padronizacao import padronizar
from .produtos import CESTA_BASICA, classificar, extrair_embalagem, normalizar
from .rota import custo_do_trajeto, trajeto_em_linha_reta

GENERICOS = {normalizar(v[0]): k for k, v in CESTA_BASICA.items()}


def plano(itens):
    grupos = defaultdict(Decimal)
    for _, nome, quantidade, unidade, _ in itens:
        qtd = Decimal(str(quantidade))
        if unidade in ("g", "ML"):
            qtd /= 1000
            unidade = "KG" if unidade == "g" else "L"
        grupos[nome, unidade] += qtd
    return [{"nome": n, "qtd": float(q), "unidade": u} for (n, u), q in grupos.items()]


def corresponde(nome, descricoes, categoria):
    chave = normalizar(nome)
    if chave in GENERICOS:
        return GENERICOS[chave] == categoria
    return any(chave in (normalizar(d), normalizar(padronizar(d).nome)) for d in descricoes)


def medida(descricao, unidade):
    un = unidade.strip().upper()
    if un in ("KG", "L", "LT", "G", "ML"):
        return (0.001 if un in ("G", "ML") else 1, "L" if un in ("L", "LT", "ML") else "KG", False)
    embalagem = extrair_embalagem(descricao)
    if embalagem:
        return embalagem[0], embalagem[1].upper(), True
    return None, None, True


def comparar_lista(linhas, precos, locais, origem, consumo, combustivel):
    produtos = agrupar_produtos(precos)
    mercados = {o.cnpj: o.mercado for p in produtos for o in p.ofertas}
    resultado = []
    for cnpj, mercado in mercados.items():
        valores = []
        for item in linhas:
            opcoes = []
            for p in produtos:
                if not corresponde(item["nome"], [p.descricao, *p.no_cupom], p.item_cesta):
                    continue
                for o in p.ofertas:
                    if o.cnpj != cnpj:
                        continue
                    tamanho, un, empacotado = medida(p.descricao, o.unidade)
                    qtd = Decimal(str(item["qtd"]))
                    if item["unidade"] != "emb":
                        if un != item["unidade"] or not tamanho:
                            continue
                        qtd /= Decimal(str(tamanho))
                        if empacotado:
                            qtd = qtd.to_integral_value(rounding=ROUND_CEILING)
                    opcoes.append((round(float(qtd) * o.preco, 2), o.observado_em.date().isoformat()))
            melhor = min(opcoes) if opcoes else (None, None)
            valores.append({**item, "valor": melhor[0], "data": melhor[1]})
        cobertura = sum(v["valor"] is not None for v in valores)
        subtotal = round(sum(v["valor"] or 0 for v in valores), 2)
        km = viagem = None
        if origem and cnpj in locais:
            km = trajeto_em_linha_reta(origem, locais[cnpj]).distancia_km
            viagem = custo_do_trajeto(km, consumo, combustivel)
        completo = bool(linhas) and cobertura == len(linhas)
        total = round(subtotal + (viagem or 0), 2) if completo and (not origem or viagem is not None) else None
        resultado.append(dict(cnpj=cnpj, mercado=mercado, itens=valores, cobertura=cobertura,
                              km_ida_volta=round(km * 2, 2) if km is not None else None, subtotal=subtotal, viagem=viagem, total=total, completo=completo))
    return sorted(resultado, key=lambda m: (m["total"] is None, m["total"] or 0, -m["cobertura"], m["mercado"]))


def conferir(linhas, cupom):
    restantes = [float(i["quantidade"]) for i in cupom["itens"]]
    resultado = []
    # A marca e a embalagem específicas têm prioridade sobre pedidos genéricos.
    for pedido in sorted(linhas, key=lambda i: normalizar(i["nome"]) in GENERICOS):
        achado = pago = 0
        for idx, i in enumerate(cupom["itens"]):
            if restantes[idx] <= 0 or achado >= pedido["qtd"]:
                continue
            desc = i["descricao"]
            if not corresponde(pedido["nome"], [desc], classificar(desc).item):
                continue
            fator, un, embalado = medida(desc, i["unidade"])
            if pedido["unidade"] == "emb" and embalado:
                fator = 1
            elif not fator or un != pedido["unidade"]:
                continue
            usado = min(restantes[idx], (pedido["qtd"] - achado) / fator)
            restantes[idx] -= usado
            achado += usado * fator
            pago += usado * i["valor_total"] / i["quantidade"]
        resultado.append({**pedido, "achado": round(achado, 6), "pago": round(pago, 2)})
    extras = [(i["descricao"], round(q, 6), i["unidade"]) for i, q in zip(cupom["itens"], restantes) if q > .000001]
    return resultado, extras
