-- Esquema do TáBão
-- Cole no Supabase: menu lateral > SQL Editor > New query > Run.
-- Pode rodar mais de uma vez sem problema (tudo usa IF NOT EXISTS).
--
-- O app cria estas tabelas sozinho na primeira execucao; este arquivo
-- serve para criar antes e conferir no painel que deu certo.

create table if not exists estabelecimentos (
    cnpj        text primary key,
    nome        text not null,
    endereco    text not null default '',
    bairro      text not null default '',
    cep         text not null default '',
    latitude    double precision,
    longitude   double precision,
    precisao    text not null default ''
);

create table if not exists cupons (
    chave         text primary key,
    cnpj          text references estabelecimentos(cnpj),
    emitido_em    timestamptz,
    processado_em timestamptz not null default now()
);

create table if not exists precos (
    id                 bigserial primary key,
    chave_cupom        text references cupons(chave) on delete cascade,
    cnpj               text not null,
    nome_estabelecimento text not null default '',
    descricao_original text not null,
    codigo             text not null default '',
    categoria          text not null default 'outros',
    item_cesta         text,
    preco              numeric(12,4) not null,
    unidade            text not null default '',
    observado_em       timestamptz not null
);

create index if not exists precos_item_cesta_idx on precos (item_cesta);
create index if not exists precos_cnpj_idx       on precos (cnpj);
create index if not exists precos_categoria_idx  on precos (categoria);
create index if not exists precos_observado_idx  on precos (observado_em desc);

create table if not exists usuarios (
    id                text primary key,
    email             text not null unique,
    nome              text not null,
    senha_hash        text not null,
    combustivel       text not null default 'gasolina',
    preco_combustivel numeric(6,3),
    consumo_km_l      numeric(5,2),
    criado_em         timestamptz not null default now()
);

create table if not exists listas (
    id text primary key,
    usuario_id text not null references usuarios(id) on delete cascade,
    nome text not null
);
create index if not exists listas_usuario_idx on listas(usuario_id);
create table if not exists itens_lista (
    id bigserial primary key,
    lista_id text not null references listas(id) on delete cascade,
    nome text not null,
    tipo text not null,
    quantidade numeric(15,3) not null check (quantidade > 0),
    unidade text not null,
    constraint itens_lista_medida_v2 check ((tipo = 'solido' and unidade in ('KG','g')) or
           (tipo = 'liquido' and unidade in ('ML','L')) or
           (tipo in ('solido','liquido','unitario') and unidade = 'emb' and quantidade = trunc(quantidade)))
);
do $$
begin
    if not exists (select 1 from pg_constraint where conrelid = 'itens_lista'::regclass
                   and conname = 'itens_lista_medida_v2') then
        lock table itens_lista in access exclusive mode;
        if exists (select 1 from pg_constraint where conrelid = 'itens_lista'::regclass
                   and conname = 'itens_lista_medida_v2') then return; end if;
        alter table itens_lista drop constraint if exists itens_lista_check;
        alter table itens_lista drop constraint if exists itens_lista_medida;
        alter table itens_lista add constraint itens_lista_medida_v2 check (
            (tipo = 'solido' and unidade in ('KG','g')) or
            (tipo = 'liquido' and unidade in ('ML','L')) or
            (tipo in ('solido','liquido','unitario') and unidade = 'emb' and quantidade = trunc(quantidade))
        );
    end if;
end $$;
create index if not exists itens_lista_lista_idx on itens_lista(lista_id);
create table if not exists historico_cupons (
    usuario_id text not null references usuarios(id) on delete cascade,
    chave text not null references cupons(chave) on delete cascade,
    registrado_em timestamptz not null default now(),
    primary key (usuario_id, chave)
);

alter table itens_lista add column if not exists comprado boolean not null default false;
alter table listas add column if not exists previsao jsonb;
alter table listas add column if not exists orcamento numeric(12,2) check (orcamento >= 0);
alter table historico_cupons add column if not exists detalhes jsonb;
