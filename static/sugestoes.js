(() => {
  const campo = document.querySelector("#q");
  const lista = document.querySelector("#sugestoes");
  const nomes = JSON.parse(document.querySelector("#opcoes-produto").textContent);
  const normal = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLocaleLowerCase("pt-BR");
  const catalogo = nomes.map(nome => ({nome, busca: normal(nome)}));
  let ativo = -1;
  campo.setAttribute("role", "combobox");
  campo.setAttribute("aria-autocomplete", "list");
  campo.setAttribute("aria-controls", lista.id);
  campo.setAttribute("aria-expanded", "false");
  lista.setAttribute("role", "listbox");
  lista.setAttribute("aria-label", "Produtos sugeridos");
  function fechar() {
    lista.hidden = true;
    campo.setAttribute("aria-expanded", "false");
    campo.removeAttribute("aria-activedescendant");
    ativo = -1;
  }
  function mostrar() {
    const partes = normal(campo.value.trim()).split(/\s+/);
    const opcoes = catalogo.filter(p => partes.every(t => p.busca.includes(t)));
    lista.replaceChildren();
    ativo = -1;
    campo.removeAttribute("aria-activedescendant");
    opcoes.forEach(({nome}, i) => {
      const el = document.createElement("div");
      el.textContent = nome;
      el.id = "opcao-" + i;
      el.setAttribute("role","option");
      el.setAttribute("aria-selected","false");
      lista.append(el);
    });
    if (!opcoes.length) { fechar(); return; }
    lista.hidden = false;
    lista.scrollTop = 0;
    campo.setAttribute("aria-expanded","true");
  }
  function escolher(el) {
    campo.value = el.textContent;
    fechar();
    campo.form.requestSubmit();
  }
  campo.addEventListener("input", mostrar);
  campo.addEventListener("focus", mostrar);
  campo.addEventListener("click", () => { if (lista.hidden) mostrar(); });
  campo.addEventListener("blur", fechar);
  lista.addEventListener("mousedown", e => e.preventDefault());
  lista.addEventListener("click", e => { if (e.target.matches('[role="option"]')) escolher(e.target); });
  campo.addEventListener("keydown", e => {
    if (e.key === "Escape") { fechar(); return; }
    if (e.key === "Enter" && ativo >= 0 && !lista.hidden) {
      e.preventDefault(); escolher(lista.children[ativo]); return;
    }
    if (!["ArrowDown","ArrowUp"].includes(e.key)) return;
    if (lista.hidden) mostrar();
    if (!lista.children.length) return;
    e.preventDefault();
    if (ativo >= 0) lista.children[ativo].setAttribute("aria-selected","false");
    ativo = e.key === "ArrowDown" ? Math.min(ativo + 1, lista.children.length - 1) : Math.max(0, ativo - 1);
    const el = lista.children[ativo];
    el.setAttribute("aria-selected","true");
    campo.setAttribute("aria-activedescendant",el.id);
    el.scrollIntoView({block:"nearest"});
  });
})();
