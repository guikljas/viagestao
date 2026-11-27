"""Interface web do ViaGestão, pronta para hospedagem WSGI."""

import os, tempfile, uuid
from datetime import date
from functools import wraps
from flask import (
    Flask,
    g,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
    send_file,
)
import database as db
from utils import fmt_placa
from analise import (
    analisar_consumo_mes,
    analisar_mes,
    analisar_viagem,
    analisar_frota_historica,
    analisar_rentabilidade,
    calcular_alertas_operacionais,
    calcular_rateio_custos_gerais,
)
from importar_historico_zip import (
    consolidar_motoristas,
    definir_codigos,
    consolidar_veiculos,
    definir_codigos_veiculos,
)
from mapa_estados import calcular_mapa_estados
from relatorio_mensal_dados import obter_dados_relatorio_mensal

app = Flask(__name__, static_folder="public", static_url_path="/static")
app.config.update(
    SECRET_KEY=os.environ.get(
        "VIAGESTAO_SECRET", "desenvolvimento-local-altere-em-producao"
    ),
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,
)
app.jinja_env.filters["placa"] = fmt_placa
db.inicializar()


@app.before_request
def abrir_escopo_leitura():
    g.escopo_leitura = db.escopo_leitura()
    g.escopo_leitura.__enter__()


@app.teardown_request
def fechar_escopo_leitura(erro=None):
    escopo = g.pop("escopo_leitura", None)
    if escopo is not None:
        escopo.__exit__(type(erro) if erro else None, erro, None)


def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return wrapped


def context():
    empresas = db.listar_empresas(session["user_id"])
    if not empresas:
        session.clear()
        abort(403)

    empresa_padrao = session.get("empresa_id", empresas[0]["id"])
    empresa_id = request.args.get("empresa", empresa_padrao, type=int)
    if empresa_id is None:
        empresa_id = empresa_padrao
    if not any(item["id"] == empresa_id for item in empresas):
        empresa_id = empresas[0]["id"]
    session["empresa_id"] = empresa_id
    return empresas, empresa_id, next(e for e in empresas if e["id"] == empresa_id)


def numero(valor, padrao=0.0):
    """Aceita números digitados no padrão brasileiro sem perder a validação."""
    texto = (valor or "").strip()
    # Campo number envia 502.73; a digitação brasileira normalmente é 502,73
    # ou 1.502,73. Tratamos ambos sem alterar a escala do valor.
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    return float(texto) if texto else padrao


def viagens_da_empresa(empresa_id):
    return db.listar_viagens(empresa_id)


def rota_cadastro(tipo):
    return "acesso_motoristas" if tipo == "motoristas" else "acesso_veiculos"


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = db.autenticar(
            request.form.get("email", ""), request.form.get("senha", "")
        )
        if user:
            session.clear()
            session.update(user_id=user["id"], nome=user["nome"], perfil=user["perfil"])
            return redirect(url_for("dashboard"))
        flash("E-mail ou senha inválidos.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    if session.get("user_id"):
        db.auditar(
            session["user_id"],
            session.get("empresa_id"),
            "Logout",
            "Usuário",
            session["user_id"],
        )
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def dashboard():
    empresas, eid, empresa = context()
    resumo = db.resumo_dashboard(eid)
    despesas = list(resumo["despesas"]) + [
        {**dict(item), "categoria": f"CUSTO GERAL · {item['categoria']}"}
        for item in resumo["despesas_gerais"]
    ]
    categories = {}
    for x in despesas:
        categories[x["categoria"]] = categories.get(x["categoria"], 0) + x["valor"]
    veiculos = db.listar_veiculos(eid)
    todas_viagens = resumo["viagens_dados"]
    despesas_por_viagem = {viagem["id"]: [] for viagem in todas_viagens}
    for despesa in resumo["despesas"]:
        despesas_por_viagem[despesa["viagem_id"]].append(despesa)
    frota_historica = analisar_frota_historica(
        [(viagem, despesas_por_viagem[viagem["id"]]) for viagem in todas_viagens],
        veiculos,
        resumo["despesas_gerais"],
    )
    alertas = calcular_alertas_operacionais(
        resumo["motoristas_dados"], veiculos, date.today()
    )
    return render_template(
        "dashboard.html",
        empresas=empresas,
        empresa=empresa,
        resumo=resumo,
        categories=categories,
        frota_historica=frota_historica,
        alertas=alertas,
    )


@app.get("/rentabilidade")
@login_required
def rentabilidade():
    """Mostra resultado operacional por período, rota e empresa atendida."""
    empresas, eid, empresa = context()
    hoje = date.today()
    inicio = request.args.get("inicio") or hoje.replace(day=1).isoformat()
    fim = request.args.get("fim") or hoje.isoformat()
    try:
        data_inicio = date.fromisoformat(inicio)
        data_fim = date.fromisoformat(fim)
        if data_fim < data_inicio:
            raise ValueError
    except ValueError:
        flash("Informe um período válido para a rentabilidade.", "error")
        return redirect(url_for("rentabilidade"))
    fim_exclusivo = date.fromordinal(data_fim.toordinal() + 1).isoformat()
    veiculos = {item["id"]: dict(item) for item in db.listar_veiculos(eid)}
    viagens = [
        viagem
        for viagem in viagens_da_empresa(eid)
        if veiculos.get(viagem["veiculo_id"], {}).get("participa_operacao", 1)
        and str(viagem["data_inicio"]) < fim_exclusivo
        and str(viagem["data_fim"] or viagem["data_inicio"]) >= inicio
    ]
    despesas_por_viagem = {viagem["id"]: [] for viagem in viagens}
    cargas_por_viagem = {viagem["id"]: [] for viagem in viagens}
    for item in db.listar_despesas_por_viagens(despesas_por_viagem):
        if inicio <= str(item["data"]) < fim_exclusivo:
            despesas_por_viagem[item["viagem_id"]].append(item)
    for item in db.listar_cargas_por_viagens(cargas_por_viagem):
        if inicio <= str(item["data"]) < fim_exclusivo:
            cargas_por_viagem[item["viagem_id"]].append(item)
    custos_gerais = [
        item
        for item in db.listar_despesas_gerais(eid, inicio, fim_exclusivo)
        if item["veiculo_id"] is None or item["participa_operacao"] != 0
    ]
    dados = analisar_rentabilidade(
        viagens,
        despesas_por_viagem,
        cargas_por_viagem,
        custos_gerais,
    )
    return render_template(
        "rentabilidade.html",
        empresas=empresas,
        empresa=empresa,
        dados=dados,
        inicio=inicio,
        fim=fim,
    )


@app.route("/rateio-custos", methods=["GET", "POST"])
@app.route("/manutencoes", methods=["GET", "POST"])
@login_required
def manutencoes():
    """Custos gerais de frota, rateados pelas cargas do mês."""
    empresas, eid, empresa = context()
    hoje = date.today()
    ano = max(2020, request.args.get("ano", hoje.year, type=int))
    mes = min(12, max(1, request.args.get("mes", hoje.month, type=int)))
    veiculos = db.listar_veiculos(eid)

    if request.method == "POST":
        try:
            veiculo_id = request.form.get("veiculo", type=int)
            if veiculo_id and not any(item["id"] == veiculo_id for item in veiculos):
                raise ValueError
            data_lancamento = request.form["data"]
            categoria = request.form["categoria"].strip().upper()
            if categoria not in {"MANUTENÇÃO", "SEGURO", "PEDÁGIO", "IPVA", "MULTA"}:
                raise ValueError
            identificador = db.criar_despesa_geral(
                empresa_id=eid,
                veiculo_id=veiculo_id,
                categoria=categoria,
                data=data_lancamento,
                valor=numero(request.form["valor"]),
                descricao=request.form.get("descricao"),
                estabelecimento=request.form.get("estabelecimento"),
                forma_pagamento=request.form.get("forma"),
                criado_por=session["user_id"],
            )
            db.auditar(session["user_id"], eid, "Criação", "Custo geral", identificador)
            flash("Custo geral registrado. O rateio foi recalculado com os fretes do mês.", "success")
            data_retorno = date.fromisoformat(data_lancamento)
            return redirect(url_for("manutencoes", ano=data_retorno.year, mes=data_retorno.month))
        except (TypeError, ValueError, KeyError):
            flash("Confira os dados da manutenção.", "error")
            return redirect(url_for("manutencoes", ano=ano, mes=mes))

    inicio = date(ano, mes, 1)
    fim = date(ano + 1, 1, 1) if mes == 12 else date(ano, mes + 1, 1)
    despesas_gerais = db.listar_despesas_gerais_periodo(
        eid, inicio.isoformat(), fim.isoformat()
    )
    cargas_periodo = db.listar_cargas_periodo(eid, inicio.isoformat(), fim.isoformat())
    rateio = calcular_rateio_custos_gerais(despesas_gerais, cargas_periodo)
    return render_template(
        "manutencoes.html",
        empresas=empresas,
        empresa=empresa,
        ano=ano,
        mes=mes,
        hoje=hoje.isoformat(),
        veiculos=veiculos,
        despesas_gerais=despesas_gerais,
        rateio=rateio,
    )


@app.post("/manutencoes/<int:despesa_id>/excluir")
@login_required
def excluir_manutencao(despesa_id):
    empresas, eid, empresa = context()
    despesa = next(
        (item for item in db.listar_despesas_gerais(eid) if item["id"] == despesa_id),
        None,
    )
    if not despesa:
        flash("Custo geral não encontrado nesta empresa.", "error")
    elif session["perfil"] != "Administrador" and despesa["criado_por"] != session["user_id"]:
        flash("Você não pode excluir este custo geral.", "error")
    else:
        db.excluir_despesa_geral(despesa_id)
        db.auditar(session["user_id"], eid, "Exclusão", "Custo geral", despesa_id)
        flash("Custo geral excluído.", "success")
    return redirect(
        url_for(
            "manutencoes",
            ano=request.form.get("ano", type=int),
            mes=request.form.get("mes", type=int),
        )
    )
@app.route("/viagens", methods=["GET", "POST"])
@login_required
def viagens():
    empresas, eid, empresa = context()
    motoristas = db.listar_motoristas(eid)
    veiculos = db.listar_veiculos(eid)
    if request.method == "POST":
        try:
            ident = db.criar_viagem(
                empresa_id=eid,
                motorista_id=int(request.form["motorista"]),
                veiculo_id=int(request.form["veiculo"]),
                data_inicio=request.form["data_inicio"],
                data_fim=None,
                origem=request.form["origem"],
                destino=request.form["destino"],
                motivo=request.form.get("motivo"),
                cliente_atividade=request.form.get("cliente"),
                hodometro_inicio=numero(request.form.get("km")),
                hodometro_fim=None,
                media_computador_bordo=None,
                valor_adiantamento=numero(request.form.get("adiantamento")),
                observacoes=request.form.get("observacoes"),
                status="Em andamento",
            )
            db.auditar(session["user_id"], eid, "Criação", "Viagem", ident)
            flash("Viagem registrada com sucesso.", "success")
        except (ValueError, KeyError):
            flash("Confira os dados obrigatórios da viagem.", "error")
        return redirect(url_for("viagens"))
    return render_template(
        "viagens.html",
        empresas=empresas,
        empresa=empresa,
        viagens=viagens_da_empresa(eid),
        motoristas=motoristas,
        veiculos=veiculos,
        hoje=date.today().isoformat(),
    )


@app.route("/atualizar-viagem", methods=["GET", "POST"])
@login_required
def atualizar_viagem():
    empresas, eid, empresa = context()
    viagens = viagens_da_empresa(eid)
    escolhida = next(
        (x for x in viagens if x["id"] == request.args.get("viagem", type=int)),
        viagens[0] if viagens else None,
    )
    if request.method == "POST":
        try:
            viagem_id = int(request.form["viagem"])
            if not any(x["id"] == viagem_id for x in viagens):
                raise ValueError
            db.atualizar_viagem(
                viagem_id,
                data_fim=request.form["data_fim"],
                hodometro_fim=numero(request.form.get("km_final")),
                media_computador_bordo=numero(request.form.get("media"), None),
                valor_devolvido=numero(request.form.get("devolvido")),
                status=request.form["status"],
                observacoes=request.form.get("observacoes"),
            )
            db.auditar(session["user_id"], eid, "Atualização", "Viagem", viagem_id)
            flash("Viagem atualizada.", "success")
        except (ValueError, KeyError):
            flash("Confira os dados de fechamento.", "error")
        return redirect(url_for("atualizar_viagem"))
    analise = (
        analisar_viagem(
            escolhida,
            db.listar_despesas(escolhida["id"]),
            db.listar_cargas(escolhida["id"]),
        )
        if escolhida
        else None
    )
    return render_template(
        "atualizar_viagem.html",
        empresas=empresas,
        empresa=empresa,
        viagens=viagens,
        viagem=escolhida,
        analise=analise,
        hoje=date.today().isoformat(),
        motoristas=db.listar_motoristas(eid),
        veiculos=db.listar_veiculos(eid),
    )


@app.post("/editar-viagem")
@login_required
def editar_viagem():
    empresas, eid, empresa = context()
    viagem_id = request.form.get("viagem", type=int)
    viagem = next((x for x in viagens_da_empresa(eid) if x["id"] == viagem_id), None)
    if not viagem:
        flash("Viagem não encontrada nesta empresa.", "error")
    else:
        try:
            motorista_id = int(request.form["motorista"])
            veiculo_id = int(request.form["veiculo"])
            if not any(x["id"] == motorista_id for x in db.listar_motoristas(eid)):
                raise ValueError
            if not any(x["id"] == veiculo_id for x in db.listar_veiculos(eid)):
                raise ValueError
            db.atualizar_dados_basicos_viagem(
                viagem_id,
                motorista_id=motorista_id,
                veiculo_id=veiculo_id,
                data_inicio=request.form["data_inicio"],
                origem=request.form.get("origem"),
                destino=request.form.get("destino"),
                motivo=request.form.get("motivo"),
                cliente_atividade=request.form.get("cliente"),
                hodometro_inicio=numero(request.form.get("km_inicial")),
                valor_adiantamento=numero(request.form.get("adiantamento")),
                observacoes=request.form.get("observacoes"),
            )
            db.auditar(
                session["user_id"], eid, "Edição de dados básicos", "Viagem", viagem_id
            )
            flash("Informações básicas da viagem atualizadas.", "success")
        except (ValueError, KeyError):
            flash("Confira os dados básicos da viagem.", "error")
    return redirect(url_for("atualizar_viagem", viagem=viagem_id))


@app.post("/excluir-viagem")
@login_required
def excluir_viagem():
    empresas, eid, empresa = context()
    viagem_id = request.form.get("viagem", type=int)
    viagem = next((x for x in viagens_da_empresa(eid) if x["id"] == viagem_id), None)
    if session["perfil"] != "Administrador":
        flash("Apenas administradores podem excluir viagens.", "error")
    elif not viagem:
        flash("Viagem não encontrada nesta empresa.", "error")
    else:
        db.excluir_viagem(viagem_id)
        db.auditar(session["user_id"], eid, "Exclusão", "Viagem", viagem_id)
        flash("Viagem e seus lançamentos foram excluídos.", "success")
    return redirect(url_for("atualizar_viagem"))


@app.route("/despesas", methods=["GET", "POST"])
@login_required
def despesas():
    empresas, eid, empresa = context()
    viagens = db.listar_viagens(eid)
    viagem_id = request.args.get("viagem", type=int)
    if not any(x["id"] == viagem_id for x in viagens):
        viagem_id = viagens[0]["id"] if viagens else None

    if request.method == "POST":
        try:
            viagem_id = int(request.form["viagem"])
            if not any(x["id"] == viagem_id for x in viagens):
                raise ValueError
            ident = db.criar_despesa(
                viagem_id=viagem_id,
                categoria=request.form["categoria"],
                data=request.form["data"],
                valor=numero(request.form["valor"]),
                litros=numero(request.form.get("litros"), None),
                local_abastecimento=request.form.get("local"),
                descricao=request.form.get("descricao"),
                estabelecimento=request.form.get("estabelecimento"),
                forma_pagamento=request.form.get("forma"),
                quilometragem=numero(request.form.get("quilometragem"), None),
                criado_por=session["user_id"],
            )
            db.auditar(session["user_id"], eid, "Criação", "Despesa", ident)
            flash("Despesa enviada para aprovação.", "success")
        except (ValueError, KeyError):
            flash("Confira os dados da despesa.", "error")
        return redirect(url_for("despesas", viagem=viagem_id))

    return render_template(
        "despesas.html",
        empresas=empresas,
        empresa=empresa,
        despesas=db.listar_despesas(viagem_id=viagem_id) if viagem_id else [],
        viagens=viagens,
        viagem_id=viagem_id,
        categorias=[
            "COMBUSTIVEL",
            "PEDAGIO",
            "REFEICAO",
            "DIARIA",
            "HOSPEDAGEM",
            "ESTACIONAMENTO",
            "MANUTENCAO",
            "LAVAGEM",
            "TRANSPORTE",
            "ARLA",
            "CHAPA",
            "OUTRAS",
        ],
        hoje=date.today().isoformat(),
    )


@app.post("/despesas/<int:despesa_id>/<acao>")
@login_required
def acao_despesa(despesa_id, acao):
    return _processar_acao_despesa(despesa_id, acao)


def _processar_acao_despesa(despesa_id, acao):
    empresas, eid, empresa = context()
    despesa = next(
        (x for x in db.listar_despesas(empresa_id=eid) if x["id"] == despesa_id), None
    )
    if not despesa:
        flash("Despesa não encontrada nesta empresa.", "error")
    elif session["perfil"] != "Administrador":
        flash("Você não tem permissão para aprovar despesas.", "error")
    elif acao == "aprovar":
        db.alterar_status_despesa(despesa_id, "Aprovada")
        db.auditar(session["user_id"], eid, "Aprovação", "Despesa", despesa_id)
        flash("Despesa aprovada.", "success")
    elif acao == "reprovar":
        db.alterar_status_despesa(despesa_id, "Reprovada", request.form.get("motivo"))
        db.auditar(session["user_id"], eid, "Reprovação", "Despesa", despesa_id)
        flash("Despesa reprovada.", "success")
    else:
        flash("Ação de despesa inválida.", "error")
    return redirect(url_for("despesas", viagem=request.form.get("viagem", type=int)))


@app.post("/despesas/aprovar/<int:despesa_id>")
@login_required
def aprovar_despesa(despesa_id):
    """URL explícita para os botões — evita ambiguidades em proxies do deploy."""
    return _processar_acao_despesa(despesa_id, "aprovar")


@app.post("/despesas/reprovar/<int:despesa_id>")
@login_required
def reprovar_despesa(despesa_id):
    return _processar_acao_despesa(despesa_id, "reprovar")


@app.post("/aprovar-despesa")
@login_required
def aprovar_despesa_publicada():
    return _processar_acao_despesa(request.form.get("despesa_id", type=int), "aprovar")


@app.post("/despesas/<int:despesa_id>/excluir")
@login_required
def excluir_despesa(despesa_id):
    empresas, eid, empresa = context()
    despesa = next(
        (x for x in db.listar_despesas(empresa_id=eid) if x["id"] == despesa_id), None
    )
    if not despesa:
        flash("Despesa não encontrada nesta empresa.", "error")
    elif (
        session["perfil"] != "Administrador"
        and despesa["criado_por"] != session["user_id"]
    ):
        flash("Você não pode excluir esta despesa.", "error")
    else:
        db.excluir_despesa(despesa_id)
        db.auditar(session["user_id"], eid, "Exclusão", "Despesa", despesa_id)
        flash("Despesa excluída.", "success")
    return redirect(url_for("despesas", viagem=request.form.get("viagem", type=int)))


@app.post("/excluir-despesa")
@login_required
def excluir_despesa_publicada():
    return excluir_despesa(request.form.get("despesa_id", type=int))


@app.route("/cargas", methods=["GET", "POST"])
@login_required
def cargas():
    empresas, eid, empresa = context()
    viagens = viagens_da_empresa(eid)
    viagem_id = request.args.get("viagem", type=int)
    if not any(x["id"] == viagem_id for x in viagens):
        viagem_id = viagens[0]["id"] if viagens else None
    if request.method == "POST":
        try:
            viagem_id = int(request.form["viagem"])
            if not any(x["id"] == viagem_id for x in viagens):
                raise ValueError
            valor_manifesto = numero(request.form["valor_manifesto"])
            valor_retorno = numero(request.form.get("valor_retorno"))
            valor_entregue = round(valor_manifesto - valor_retorno, 2)
            if valor_manifesto <= 0 or valor_retorno < 0 or valor_entregue < 0:
                raise ValueError
            ident = db.criar_carga(
                viagem_id=viagem_id,
                empresa_cliente=request.form["cliente"].strip(),
                tipo=request.form["tipo"],
                data=request.form["data"],
                valor=valor_entregue,
                valor_manifesto=valor_manifesto,
                valor_retorno=valor_retorno,
                descricao=request.form.get("descricao"),
            )
            db.auditar(session["user_id"], eid, "Criação", "Carga", ident)
            flash("Carga lançada. O rateio considera somente o valor efetivamente entregue.", "success")
        except (ValueError, KeyError):
            flash("Confira os dados da carga.", "error")
        return redirect(url_for("cargas", viagem=request.form.get("viagem")))
    return render_template(
        "cargas.html",
        empresas=empresas,
        empresa=empresa,
        viagens=viagens,
        viagem_id=viagem_id,
        cargas=db.listar_cargas(viagem_id),
        clientes=sorted(
            set(
                ["ERIMAX", "ERIMAR", "ERIMED", "MARK", "INVICTO", "MAX", "RF"]
                + db.listar_clientes_cargas(eid)
            )
        ),
        hoje=date.today().isoformat(),
    )


@app.post("/cargas/<int:carga_id>/excluir")
@login_required
def excluir_carga(carga_id):
    empresas, eid, empresa = context()
    viagem_id = request.form.get("viagem", type=int)
    carga = db._one(
        "SELECT 1 FROM cargas c JOIN viagens v ON v.id=c.viagem_id WHERE c.id=? AND v.empresa_id=?",
        (carga_id, eid),
    )
    if not carga:
        flash("Carga não encontrada nesta empresa.", "error")
    elif session["perfil"] != "Administrador":
        flash("Você não tem permissão para excluir cargas.", "error")
    else:
        db.excluir_carga(carga_id)
        db.auditar(session["user_id"], eid, "Exclusão", "Carga", carga_id)
        flash("Carga excluída.", "success")
    return redirect(url_for("cargas", viagem=viagem_id))


@app.post("/excluir-carga")
@login_required
def excluir_carga_publicada():
    return excluir_carga(request.form.get("carga_id", type=int))


@app.get("/consultar-viagens")
@login_required
def consultar_viagens():
    empresas, eid, empresa = context()
    todas_viagens = viagens_da_empresa(eid)
    tamanho = request.args.get("por_pagina", 10, type=int)
    if tamanho not in (5, 10, 20):
        tamanho = 10
    total = len(todas_viagens)
    paginas = max(1, (total + tamanho - 1) // tamanho)
    pagina = max(1, min(request.args.get("pagina", 1, type=int), paginas))
    viagem_id = request.args.get("viagem", type=int)
    escolhida = next((x for x in todas_viagens if x["id"] == viagem_id), None)
    # Ao entrar na consulta, abre a mais recente; a seleção seguinte preserva
    # a página atual sem renderizar a lista inteira de viagens.
    if escolhida is None and todas_viagens:
        escolhida = todas_viagens[0]
    inicio = (pagina - 1) * tamanho
    viagens = todas_viagens[inicio : inicio + tamanho]
    detalhes = None
    if escolhida:
        despesas = db.listar_despesas(escolhida["id"])
        cargas_viagem = db.listar_cargas(escolhida["id"])
        detalhes = analisar_viagem(escolhida, despesas, cargas_viagem)
    return render_template(
        "consultar_viagens.html",
        empresas=empresas,
        empresa=empresa,
        viagens=viagens,
        viagem=escolhida,
        despesas=despesas if escolhida else [],
        cargas=cargas_viagem if escolhida else [],
        detalhes=detalhes,
        pagina=pagina,
        paginas=paginas,
        por_pagina=tamanho,
        total_viagens=total,
    )


@app.get("/relatorio-mensal")
@login_required
def relatorio_mensal():
    empresas, eid, empresa = context()
    hoje = date.today()
    ano = max(2020, request.args.get("ano", hoje.year, type=int))
    mes = min(12, max(1, request.args.get("mes", hoje.month, type=int)))
    pagina = min(3, max(1, request.args.get("pagina", 1, type=int)))
    relatorio = obter_dados_relatorio_mensal(
        eid, ano, mes, incluir_historico=pagina == 1, incluir_consumo=pagina == 3
    )
    dados = relatorio["dados"]
    viagens = relatorio["viagens"]
    despesas = relatorio["despesas"]
    consumo = relatorio["consumo"]
    grafico_categorias = relatorio["categorias"]
    cores = (
        ["#0d5c93", "#c61e2d", "#4d87b5", "#e55261", "#59749c", "#9e1d31"]
        if empresa["nome"] == "MARK"
        else ["#0877c7", "#38a7df", "#ff8200", "#7558c8", "#40a77a", "#d55b68"]
    )
    for indice, item in enumerate(grafico_categorias):
        item["cor"] = cores[indice % len(cores)]
    donut_css = "conic-gradient(#e6edf4 0 100%)"
    historico = relatorio["historico"]
    mapa_estados = {}
    if pagina == 1:
        fatias = []
        acumulado = 0
        for item in grafico_categorias:
            fim = acumulado + item["percentual"]
            fatias.append(f"{item['cor']} {acumulado:.2f}% {fim:.2f}%")
            acumulado = fim
        donut_css = "conic-gradient(" + ", ".join(fatias) + ")" if fatias else donut_css
        maior = max([x["despesa"] for x in historico] + [1])
        for item in historico:
            item["altura"] = (
                max(4, round(item["despesa"] / maior * 100)) if item["despesa"] else 0
            )
    elif pagina == 2:
        mapa_estados = calcular_mapa_estados(viagens, relatorio["despesas_viagem"])
    return render_template(
        "relatorio_mensal.html",
        empresas=empresas,
        empresa=empresa,
        ano=ano,
        mes=mes,
        pagina=pagina,
        dados=dados,
        consumo=consumo,
        viagens=viagens,
        grafico_categorias=grafico_categorias,
        donut_css=donut_css,
        historico=historico,
        mapa_estados=mapa_estados,
        manutencoes=relatorio["manutencoes"],
        rateio_custos_gerais=relatorio["rateio_custos_gerais"],
    )


@app.get("/relatorio-mensal/exportar-pptx")
@login_required
def exportar_relatorio_mensal_pptx():
    """Baixa um relatório executivo da empresa ativa no período selecionado."""
    empresas, eid, empresa = context()
    hoje = date.today()
    ano = max(2020, request.args.get("ano", hoje.year, type=int))
    mes = min(12, max(1, request.args.get("mes", hoje.month, type=int)))
    relatorio = obter_dados_relatorio_mensal(eid, ano, mes)

    if not (relatorio["viagens"] or relatorio["despesas"] or relatorio["cargas"]):
        flash("Não há dados no período selecionado para gerar uma apresentação.", "error")
        return redirect(url_for("relatorio_mensal", ano=ano, mes=mes, pagina=1))

    transicao = request.args.get("transicao", "morph").lower()
    if transicao not in ("fade", "morph"):
        transicao = "morph"

    try:
        # Mantém o restante do sistema disponível mesmo se o ambiente de
        # hospedagem ainda estiver instalando a dependência de PowerPoint.
        from powerpoint_report import gerar_relatorio_powerpoint

        arquivo = gerar_relatorio_powerpoint(
            empresa["nome"], relatorio, transicao=transicao
        )
    except ModuleNotFoundError:
        flash(
            "O módulo de PowerPoint ainda não está disponível no servidor. "
            "Tente novamente após a conclusão do deploy.",
            "error",
        )
        return redirect(url_for("relatorio_mensal", ano=ano, mes=mes, pagina=1))
    sufixo = "_Morph" if transicao == "morph" else ""
    nome = (
        f"Relatorio_Mensal_{empresa['nome']}_{relatorio['nome_mes']}_{ano}{sufixo}.pptx"
    )
    return send_file(
        arquivo,
        as_attachment=True,
        download_name=nome,
        mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )


@app.route("/cadastros/<tipo>")
@login_required
def cadastros(tipo):
    if tipo not in ("motoristas", "veiculos"):
        return redirect(url_for("dashboard"))
    empresas, eid, empresa = context()
    dados = (
        db.listar_motoristas(eid) if tipo == "motoristas" else db.listar_veiculos(eid)
    )
    return render_template(
        "cadastros.html",
        empresas=empresas,
        empresa=empresa,
        tipo=tipo,
        dados=dados,
        motoristas=db.listar_motoristas(eid),
    )


@app.get("/motoristas")
@login_required
def acesso_motoristas():
    empresas, eid, empresa = context()
    return render_template(
        "motoristas.html",
        empresas=empresas,
        empresa=empresa,
        dados=db.listar_motoristas(eid),
    )


@app.post("/normalizar-motoristas")
@login_required
def normalizar_motoristas_publicado():
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Apenas administradores podem consolidar cadastros.", "error")
    elif empresa["nome"] not in ("MARK", "ERIMAX"):
        flash("A consolidação não está disponível para esta empresa.", "error")
    else:
        antes = len(db.listar_motoristas(eid))
        consolidar_motoristas(eid, empresa["nome"], gravar=True)
        depois = definir_codigos(eid, empresa["nome"], gravar=True)
        db.auditar(session["user_id"], eid, "Consolidação de motoristas", "Motorista")
        flash(
            f"Cadastros da {empresa['nome']} normalizados: {antes-depois} duplicidade(s) unificada(s) e {depois} código(s) atualizados.",
            "success",
        )
    return redirect(url_for("acesso_motoristas"))


@app.get("/veiculos")
@login_required
def acesso_veiculos():
    empresas, eid, empresa = context()
    return render_template(
        "veiculos.html",
        empresas=empresas,
        empresa=empresa,
        dados=db.listar_veiculos(eid),
        motoristas=db.listar_motoristas(eid),
    )


@app.post("/normalizar-veiculos")
@login_required
def normalizar_veiculos_publicado():
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Apenas administradores podem consolidar cadastros.", "error")
    else:
        antes = len(db.listar_veiculos(eid))
        consolidar_veiculos(eid, gravar=True)
        depois = definir_codigos_veiculos(eid, empresa["nome"], gravar=True)
        db.auditar(session["user_id"], eid, "Consolidação de veículos", "Veículo")
        flash(
            f"Veículos da {empresa['nome']} normalizados: {antes-depois} duplicidade(s) unificada(s) e {depois} código(s) atualizados.",
            "success",
        )
    return redirect(url_for("acesso_veiculos"))


@app.post("/cadastros/<tipo>")
@login_required
def cadastrar(tipo):
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Apenas administradores podem alterar cadastros.", "error")
        return redirect(url_for(rota_cadastro(tipo)))
    try:
        if tipo == "motoristas":
            db.criar_motorista(
                nome=request.form["nome"],
                codigo=request.form.get("codigo"),
                cpf=request.form.get("cpf"),
                telefone=request.form.get("telefone"),
                email=request.form.get("email"),
                cnh=request.form.get("cnh"),
                categoria_cnh=request.form.get("categoria_cnh"),
                validade_cnh=request.form.get("validade_cnh") or None,
                status=request.form.get("status", "Ativo"),
                observacoes=request.form.get("observacoes"),
                empresa_id=eid,
            )
        elif tipo == "veiculos":
            placa = db.placa_padrao(request.form["placa"])
            if len(placa) != 7:
                raise ValueError("Informe uma placa válida com 7 caracteres.")
            if db._one(
                "SELECT 1 FROM veiculos WHERE empresa_id=? AND placa=?", (eid, placa)
            ):
                raise ValueError("Já existe um veículo com esta placa nesta empresa.")
            db.criar_veiculo(
                placa=placa,
                codigo=request.form.get("codigo"),
                descricao=request.form.get("modelo"),
                marca=request.form.get("marca"),
                ano=int(request.form["ano"]) if request.form.get("ano") else None,
                tipo=request.form.get("tipo"),
                quilometragem=numero(request.form.get("quilometragem")),
                status=request.form.get("status", "Ativo"),
                motorista_id=(
                    int(request.form["motorista_id"])
                    if request.form.get("motorista_id")
                    else None
                ),
                vencimento_licenciamento=request.form.get("vencimento_licenciamento") or None,
                vencimento_seguro=request.form.get("vencimento_seguro") or None,
                vencimento_ipva=request.form.get("vencimento_ipva") or None,
                proxima_manutencao=request.form.get("proxima_manutencao") or None,
                participa_operacao=1 if request.form.get("participa_operacao") else 0,
                empresa_id=eid,
            )
        else:
            raise ValueError("Cadastro inválido.")
        flash("Cadastro realizado com sucesso.", "success")
    except (ValueError, KeyError) as e:
        flash(str(e) or "Confira os dados informados.", "error")
    return redirect(url_for(rota_cadastro(tipo)))


@app.post("/cadastros/<tipo>/<int:registro_id>/excluir")
@login_required
def excluir_cadastro(tipo, registro_id):
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Apenas administradores podem excluir cadastros.", "error")
    else:
        try:
            if tipo == "motoristas":
                db.excluir_motorista(registro_id)
            elif tipo == "veiculos":
                db.excluir_veiculo(registro_id)
            else:
                raise ValueError("Cadastro inválido.")
            flash("Registro excluído.", "success")
        except ValueError as e:
            flash(str(e), "error")
    return redirect(url_for(rota_cadastro(tipo)))


@app.post("/excluir-motorista")
@login_required
def excluir_motorista_publicado():
    return excluir_cadastro("motoristas", request.form.get("registro_id", type=int))


@app.post("/excluir-veiculo")
@login_required
def excluir_veiculo_publicado():
    return excluir_cadastro("veiculos", request.form.get("registro_id", type=int))


@app.route("/cadastros/<tipo>/<int:registro_id>/editar", methods=["GET", "POST"])
@login_required
def editar_cadastro(tipo, registro_id):
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Apenas administradores podem alterar cadastros.", "error")
        return redirect(url_for(rota_cadastro(tipo)))
    dados = (
        db.listar_motoristas(eid) if tipo == "motoristas" else db.listar_veiculos(eid)
    )
    registro = next((x for x in dados if x["id"] == registro_id), None)
    if not registro:
        flash("Registro não encontrado nesta empresa.", "error")
        return redirect(url_for(rota_cadastro(tipo)))
    if request.method == "POST":
        try:
            if tipo == "motoristas":
                db.atualizar_motorista(
                    registro_id,
                    nome=request.form["nome"],
                    codigo=request.form.get("codigo"),
                    cpf=request.form.get("cpf"),
                    telefone=request.form.get("telefone"),
                    email=request.form.get("email"),
                    cnh=request.form.get("cnh"),
                    categoria_cnh=request.form.get("categoria_cnh"),
                    validade_cnh=request.form.get("validade_cnh") or None,
                    status=request.form.get("status", "Ativo"),
                    observacoes=request.form.get("observacoes"),
                )
            elif tipo == "veiculos":
                placa = db.placa_padrao(request.form["placa"])
                if len(placa) != 7:
                    raise ValueError("Informe uma placa válida com 7 caracteres.")
                if db._one(
                    "SELECT 1 FROM veiculos WHERE empresa_id=? AND placa=? AND id<>?",
                    (eid, placa, registro_id),
                ):
                    raise ValueError(
                        "Já existe um veículo com esta placa nesta empresa."
                    )
                db.atualizar_veiculo(
                    registro_id,
                    placa=placa,
                    codigo=request.form.get("codigo"),
                    marca=request.form.get("marca"),
                    descricao=request.form.get("modelo"),
                    ano=int(request.form["ano"]) if request.form.get("ano") else None,
                    tipo=request.form.get("tipo"),
                    quilometragem=numero(request.form.get("quilometragem")),
                    motorista_id=(
                        int(request.form["motorista_id"])
                        if request.form.get("motorista_id")
                        else None
                    ),
                    status=request.form["status"],
                    vencimento_licenciamento=request.form.get("vencimento_licenciamento") or None,
                    vencimento_seguro=request.form.get("vencimento_seguro") or None,
                    vencimento_ipva=request.form.get("vencimento_ipva") or None,
                    proxima_manutencao=request.form.get("proxima_manutencao") or None,
                    participa_operacao=1 if request.form.get("participa_operacao") else 0,
                )
            else:
                raise ValueError("Cadastro inválido.")
            flash("Cadastro atualizado com sucesso.", "success")
        except (ValueError, KeyError) as e:
            flash(str(e) or "Confira os dados informados.", "error")
        return redirect(url_for(rota_cadastro(tipo)))
    acao_formulario = (
        url_for("editar_motorista_publicado", registro_id=registro_id)
        if tipo == "motoristas"
        else url_for("editar_veiculo_publicado", registro_id=registro_id)
    )
    return render_template(
        "editar_cadastro.html",
        empresas=empresas,
        empresa=empresa,
        tipo=tipo,
        registro=registro,
        motoristas=db.listar_motoristas(eid),
        acao_formulario=acao_formulario,
    )


@app.route("/editar-motorista", methods=["GET", "POST"])
@login_required
def editar_motorista_publicado():
    return editar_cadastro("motoristas", request.values.get("registro_id", type=int))


@app.route("/editar-veiculo", methods=["GET", "POST"])
@login_required
def editar_veiculo_publicado():
    return editar_cadastro("veiculos", request.values.get("registro_id", type=int))


@app.route("/usuarios", methods=["GET", "POST"])
@login_required
def usuarios():
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Acesso restrito a administradores.", "error")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        try:
            db.criar_usuario(
                request.form["nome"],
                request.form["email"],
                request.form["senha"],
                request.form["perfil"],
                [int(x) for x in request.form.getlist("empresas")],
            )
            flash("Usuário cadastrado com sucesso.", "success")
        except Exception:
            flash(
                "Não foi possível cadastrar. Confira e-mail, senha e empresas.", "error"
            )
        return redirect(url_for("usuarios"))
    return render_template(
        "usuarios.html",
        empresas=empresas,
        empresa=empresa,
        usuarios=db.listar_usuarios(),
        perfis=db.PERFIS,
    )


@app.route("/usuarios/<int:usuario_id>/editar", methods=["GET", "POST"])
@login_required
def editar_usuario(usuario_id):
    empresas, eid, empresa = context()
    if session["perfil"] != "Administrador":
        flash("Acesso restrito a administradores.", "error")
        return redirect(url_for("dashboard"))

    usuario = db.obter_usuario(usuario_id)
    if not usuario:
        flash("Usuário não encontrado.", "error")
        return redirect(url_for("usuarios"))

    empresas_atribuidas = {
        item["empresa_id"] for item in db.empresas_do_usuario(usuario_id)
    }
    if request.method == "POST":
        perfil = request.form.get("perfil", "Usuário")
        ativo = request.form.get("ativo") == "1"
        empresas_selecionadas = [int(item) for item in request.form.getlist("empresas")]
        remove_administrador = usuario["perfil"] == "Administrador" and (
            perfil != "Administrador" or not ativo
        )
        if remove_administrador and not db.possui_outro_administrador(usuario_id):
            flash("Mantenha pelo menos um administrador ativo no sistema.", "error")
        elif usuario_id == session["user_id"] and (
            perfil != "Administrador" or not ativo
        ):
            flash("Você não pode remover seu próprio acesso administrativo.", "error")
        else:
            try:
                db.atualizar_usuario(
                    usuario_id=usuario_id,
                    nome=request.form["nome"],
                    email=request.form["email"],
                    perfil=perfil,
                    ativo=ativo,
                    empresas=empresas_selecionadas,
                    senha=request.form.get("senha") or None,
                )
                db.auditar(
                    session["user_id"],
                    eid,
                    "Edição de usuário",
                    "Usuário",
                    usuario_id,
                )
                flash("Usuário atualizado com sucesso.", "success")
                return redirect(url_for("usuarios"))
            except Exception:
                flash("Confira os dados e as empresas selecionadas.", "error")
        usuario = db.obter_usuario(usuario_id)
        empresas_atribuidas = {
            item["empresa_id"] for item in db.empresas_do_usuario(usuario_id)
        }

    return render_template(
        "editar_usuario.html",
        empresas=empresas,
        empresa=empresa,
        usuario=usuario,
        empresas_atribuidas=empresas_atribuidas,
        perfis=db.PERFIS,
    )


@app.post("/usuarios/<int:usuario_id>/excluir")
@login_required
def excluir_usuario(usuario_id):
    usuario = db.obter_usuario(usuario_id)
    if session["perfil"] != "Administrador" or usuario_id == session["user_id"]:
        flash("Não é permitido excluir este usuário.", "error")
    elif not usuario:
        flash("Usuário não encontrado.", "error")
    elif usuario["perfil"] == "Administrador" and not db.possui_outro_administrador(
        usuario_id
    ):
        flash("Mantenha pelo menos um administrador ativo no sistema.", "error")
    else:
        db.excluir_usuario(usuario_id)
        flash("Usuário excluído.", "success")
    return redirect(url_for("usuarios"))


@app.post("/excluir-usuario")
@login_required
def excluir_usuario_publicado():
    return excluir_usuario(request.form.get("usuario_id", type=int))


@app.get("/excel")
@app.get("/relatorios/excel")
@login_required
def exportar_excel():
    context()
    # Carrega a biblioteca de planilhas apenas quando o arquivo é solicitado.
    from relatorio import gerar_relatorio

    # Em funções Vercel apenas /tmp é gravável; localmente também funciona.
    caminho = os.path.join(
        tempfile.gettempdir(),
        f"relatorio_corporativo_{uuid.uuid4().hex}.xlsx",
    )
    # O arquivo corporativo sempre combina MARK e ERIMAX. A coluna EMPRESA
    # presente em cada aba identifica a origem de cada lançamento.
    gerar_relatorio(empresa_id=None, caminho_saida=caminho)
    return send_file(
        caminho,
        as_attachment=True,
        download_name="relatorio_corporativo_mark_erimax.xlsx",
    )


@app.get("/relatorios")
@login_required
def relatorios():
    empresas, eid, empresa = context()
    return render_template("relatorios.html", empresas=empresas, empresa=empresa)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8502)), debug=False)
