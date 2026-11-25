"""Carrega a amostra pública no PostgreSQL de desenvolvimento (somente local)."""
import json
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

from tabao.categorias import categorizar
from tabao.produtos import classificar, extrair_embalagem


def importar():
    raiz = Path(__file__).resolve().parent
    url = (raiz / "dados/postgres-url.txt").read_text().strip()
    if urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("A amostra requer um banco local.")
    amostra = json.loads((raiz / "dados_iniciais/amostra_publica.json").read_text("utf-8"))
    adicionados = 0
    with psycopg.connect(url) as conexao:
        conexao.execute("select pg_advisory_xact_lock(50812511)")
        for mercado in amostra["mercados"]:
            cnpj = mercado["cnpj"]
            conexao.execute("""
                insert into estabelecimentos(cnpj,nome,endereco,latitude,longitude,precisao)
                values (%(cnpj)s,%(nome)s,%(endereco)s,%(latitude)s,%(longitude)s,%(precisao)s)
                on conflict(cnpj) do update set latitude=excluded.latitude,
                    longitude=excluded.longitude, precisao=excluded.precisao
                where estabelecimentos.latitude is null or estabelecimentos.longitude is null
            """, mercado)
            for item in mercado["itens"]:
                nome = item["produto"]
                preco = item["preco"]
                unidade = item["unidade"]
                tamanho = extrair_embalagem(nome)
                if tamanho and tamanho[0] > 0 and unidade == "un.":
                    preco = round(preco / tamanho[0], 4)
                    unidade = "un. padrão"
                cesta = classificar(nome).item if tamanho or unidade == "kg" else None
                insercao = conexao.execute("""
                    insert into precos(cnpj,nome_estabelecimento,descricao_original,preco,
                        unidade,categoria,item_cesta,observado_em)
                    select %s,%s,%s,%s,%s,%s,%s,%s::date
                    where not exists (select 1 from precos where cnpj=%s and
                        observado_em::date=%s::date and (descricao_original=%s or chave_cupom is not null))
                """, (cnpj, mercado["nome"], nome, preco, unidade, categorizar(nome),
                      cesta, item["data"], cnpj, item["data"], nome))
                adicionados += insercao.rowcount
    return adicionados


if __name__ == "__main__":
    print(f"{importar()} preços históricos adicionados.")
