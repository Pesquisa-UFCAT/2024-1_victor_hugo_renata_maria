"""
Função objetivo de manutenção com FASE DE PROPAGAÇÃO (rascunho de trabalho).

Estende o esquema da apresentação (paper_final/apt, seção "Optimization formulation"):

    min_{g_lim}  c_rep * N_rep(g_lim) + c_fail * E[N_fail(g_lim)]

para que a "falha" não seja só g(t) = 0 (despassivação), mas uma cadeia de estados:

    passivada --(g=0)--> despassivada/corroendo --(x_crack)--> fissura/destacamento
                                                 --(perda de seção)--> falha estrutural

O emulador (nuvem de g) só diz QUANDO a armadura despassiva. Depois disso, o dano evolui por um
modelo de propagação separado (Faraday), com poucos parâmetros. Se `Propagacao.x_crack = 0` e
`x_struct = inf`, o código reduz exatamente ao problema da apresentação (falha = g <= 0).

Plano de manutenção (como no slide 01_policy): o cronograma é calculado UMA VEZ a partir da
margem de projeto g_d(t) (quantil de 5 % da nuvem); a viga real é aleatória. É isso que cria o
trade-off. Se o reparo fosse disparado pela trajetória real da própria viga (como no notebook
05_generate_rul_dataset_renata02, célula 3), a falha em serviço nunca ocorreria e o ótimo
degeneraria em g_lim = 0.

Interface da nuvem (qualquer objeto com):
    .tau                      -> grade de idades (n_tau,), em anos, começando em 0
    .curves(u: (m,)) -> (m, n_tau)  margem g(u, tau) para cada quantil u

Uso:
    nuv_orig = NuvemGLD(l1, l2, l3, l4, tau)           # concreto original (lambdas do emulador)
    nuv_rep  = NuvemGLD(l1r, l2r, l3r, l4r, tau)       # argamassa de reparo (outro f_c)
    r = simular_politica(g_lim=6.0, nuv_orig=nuv_orig, nuv_rep=nuv_rep)
    r["custo"]   # E[C_T] em unidades de C0
"""
from __future__ import annotations
from dataclasses import dataclass, field
import numpy as np

FARADAY = 0.0116   # mm/ano por (µA/cm²): 1 µA/cm² corrói ~11,6 µm/ano de aço


# ----------------------------------------------------------------------------------------------
# 1. Parâmetros (todos HIPÓTESES de trabalho, a calibrar)
# ----------------------------------------------------------------------------------------------
@dataclass
class Custos:
    """Custos em unidades de C0 (custo de construção do elemento)."""
    rep: float = 0.10      # reparo planejado, armadura ainda passivada (g > 0)
    corr: float = 0.30     # reparo planejado, mas já despassivada: limpeza/tratamento da armadura
    crack: float = 0.50    # fissura/destacamento: falha de serviço (reparo corretivo + indiretos)
    struct: float = 5.0    # perda de seção: reforço/substituição + interdição
    taxa: float = 0.0      # taxa de desconto real (slides: aberto; ISO 15686-5 sugere 0,04)
    valor_terminal: float = 0.0   # custo se a viga chega a T despassivada e sem reparo


@dataclass
class Propagacao:
    """Evolução do dano DEPOIS da despassivação (carbonatação => corrosão ~uniforme)."""
    i_corr_med: float = 1.0     # µA/cm², mediana (faixa típica 0,5-2; conferir na literatura)
    i_corr_cov: float = 0.5     # coeficiente de variação (lognormal)
    x_crack: float = 0.05       # mm de penetração que fissura o cobrimento (0 => fissura = g<=0)
    phi0: float = 16.0          # mm, diâmetro da barra
    perda_diam: float = 0.10    # fração do diâmetro perdida = falha estrutural
    alfa_pit: float = 2.0       # fator de pite (carbonatação ~ 1-2; cloretos ~ 4-8)
    atraso_resposta: float = 0.0  # anos entre a fissura aparecer e alguém agir (liga com Δt_insp)

    @property
    def x_struct(self) -> float:
        """Penetração (mm) que produz a perda de diâmetro crítica."""
        if self.perda_diam <= 0 or not np.isfinite(self.perda_diam):
            return np.inf
        return self.perda_diam * self.phi0 / (2.0 * self.alfa_pit)

    @classmethod
    def sem_deteccao(cls) -> "Propagacao":
        """Regra B: sem inspeção ninguém sabe que a viga despassivou. Ela espera o reparo planejado
        (que passa a ser corretivo, `Custos.corr`). Não há fissura nem falha estrutural no modelo."""
        return cls(x_crack=np.inf, perda_diam=np.inf, atraso_resposta=0.0)

    @classmethod
    def desligada(cls) -> "Propagacao":
        """Reproduz o problema da apresentação: falha = g <= 0, sem fase de propagação."""
        return cls(x_crack=0.0, perda_diam=np.inf, atraso_resposta=0.0)


@dataclass
class Politica:
    """Constantes do problema (não são variáveis de decisão)."""
    T: float = 100.0            # horizonte (anos)
    q_projeto: float = 0.05     # quantil da nuvem que define g_d(t) (slide: 5 %)
    dt_min: float = 1.0         # intervalo mínimo entre reparos planejados (evita ciclos infinitos)
    k_max: int = 100            # máximo de ciclos por viga


# ----------------------------------------------------------------------------------------------
# 2. Nuvem do emulador (GLD) — mesma fórmula de functions.gld_quantile_at_u
# ----------------------------------------------------------------------------------------------
class NuvemGLD:
    """g(u, tau) = Q_GLD(u; λ1(tau), λ2(tau), λ3, λ4), com λ do emulador na grade `tau`."""

    def __init__(self, l1, l2, l3, l4, tau):
        self.tau = np.asarray(tau, float)
        self.l1, self.l2 = np.asarray(l1, float), np.asarray(l2, float)
        self.l3 = np.broadcast_to(np.asarray(l3, float), self.tau.shape)
        self.l4 = np.broadcast_to(np.asarray(l4, float), self.tau.shape)

    def curves(self, u):
        u = np.asarray(u, float)[:, None]
        q = (u ** self.l3 - 1.0) / self.l3 - ((1.0 - u) ** self.l4 - 1.0) / self.l4
        return self.l1 + q / self.l2


class NuvemSimulador:
    """Nuvem pelo SIMULADOR (Possan + variáveis latentes de f_ck, UR e cobrimento), no lugar do emulador.

    Faz o que `emulator_function_time_durability` faz, em todas as idades `tau` de uma vez, e guarda os
    quantis de g(tau). Cada viga é uma trajetória de quantil fixo u (acoplamento por quantil, como no emulador).
    Use quando os .pkl do emulador não existem. `latent_cov` é HIPÓTESE (o emulador treinado pode ter outro)."""

    def __init__(self, tau, fck=25.0, rh=55.0, cov=25.0, latent_cov=0.15, n=20_000, nu=2000, seed=2026,
                 installation_year=1980, cement_type=3, exposure_conditions=2, ad=10.0, co2_scenario="SSP2-4.5"):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from functions import generate_latent_variables, carbonation_depth_possan_by_type, co2_percentage_year
        self.tau = np.asarray(tau, float)
        nt = self.tau.size
        np.random.seed(seed)
        rh_lat, fck_lat, cov_lat = generate_latent_variables(n, cov=latent_cov, rh_base=rh)
        rh_e = np.clip(rh * rh_lat, 0.0, 100.0) / 100.0
        fc_e = np.clip(fck * fck_lat, 0.0, None)
        c_e = np.clip(cov * cov_lat, 0.0, None)
        co2 = np.array([co2_percentage_year(installation_year + t, co2_scenario) for t in self.tau])
        depth = carbonation_depth_possan_by_type(
            f_ck=np.repeat(fc_e, nt), t=np.tile(self.tau, n), ur=np.repeat(rh_e, nt), co_2=np.tile(co2, n),
            cement_type=cement_type, exposure_conditions=exposure_conditions, ad=ad)
        depth = np.maximum.accumulate(np.asarray(depth, float).reshape(n, nt), axis=1)
        self.nu = nu
        self.Q = np.quantile(c_e[:, None] - depth, (np.arange(nu) + 0.5) / nu, axis=0)   # Q[u, tau]

    def curves(self, u):
        i = np.clip((np.asarray(u, float) * self.nu).astype(int), 0, self.nu - 1)
        return self.Q[i]


class NuvemSintetica:
    """g = c - K(u) sqrt(tau), K lognormal. Só para testar a lógica sem o emulador.
    Com c=25, K_med=3,44 e CoV~0,33, o quantil de 5 % dá K=5,9 (os números do slide 01_policy)."""

    def __init__(self, tau, c=25.0, k_med=3.44, sigma_ln=0.33):
        from scipy.stats import norm
        self.tau, self.c, self.k_med, self.s, self._ppf = np.asarray(tau, float), c, k_med, sigma_ln, norm.ppf

    def curves(self, u):
        k = self.k_med * np.exp(self.s * self._ppf(1.0 - np.asarray(u, float)))  # g cresce com u; K cai
        return self.c - k[:, None] * np.sqrt(self.tau)[None, :]


# ----------------------------------------------------------------------------------------------
# 3. Utilitários
# ----------------------------------------------------------------------------------------------
def primeiro_cruzamento(tau, G, limiar):
    """Primeira idade em que cada linha de G (m, n_tau) fica <= limiar (interpolação linear). inf se nunca."""
    abaixo = G <= limiar
    existe = abaixo.any(axis=1)
    out = np.full(G.shape[0], np.inf)
    if not existe.any():
        return out
    r = np.where(existe)[0]
    i = abaixo[r].argmax(axis=1)
    i0 = np.maximum(i - 1, 0)
    g0, g1 = G[r, i0], G[r, i]
    frac = np.divide(limiar - g0, g1 - g0, out=np.zeros_like(g0), where=(g1 != g0))
    out[r] = tau[i0] + np.clip(frac, 0.0, 1.0) * (tau[i] - tau[i0])
    return out


def margem_de_projeto(nuvem, q):
    """g_d(tau): quantil q da nuvem (curva monótona, como no emulador)."""
    return np.minimum.accumulate(nuvem.curves(np.array([q]))[0])


def intervalo_planejado(nuvem, g_lim, pol: Politica):
    """Tempo (a partir do início do ciclo) em que g_d(tau) atinge g_lim. É o Δt do cronograma."""
    gd = margem_de_projeto(nuvem, pol.q_projeto)
    dt = primeiro_cruzamento(nuvem.tau, gd[None, :], g_lim)[0]
    return max(dt, pol.dt_min)


def intervalos_informacao_perfeita(g_lim, nuvem, T=100.0, M=20_000, seed=7, u_lim=(0.01, 0.99), k_max=12):
    """Regime do notebook da Renata: cada viga é reparada quando a sua trajetória REAL cruza g_lim
    (informação perfeita e contínua). Reinicia com um novo quantil u. Devolve uma lista de vetores:
    o k-ésimo traz os intervalos Δt_k das vigas que chegaram ao k-ésimo reparo dentro do horizonte."""
    r = np.random.default_rng(seed)
    t0, ativo, saida = np.zeros(M), np.ones(M, bool), []
    for _ in range(k_max):
        idx = np.where(ativo)[0]
        if idx.size == 0:
            break
        G = np.minimum.accumulate(nuvem.curves(r.uniform(*u_lim, idx.size)), axis=1)
        dt = primeiro_cruzamento(nuvem.tau, G, g_lim)
        reparou = (t0[idx] + dt) < T - 1e-9
        saida.append(dt[reparou])
        t0[idx[reparou]] += dt[reparou]
        ativo[idx[~reparou]] = False
    return saida


def u_para_despassivar_em(nuvem, tau_alvo):
    """Quantil u cuja trajetória cruza g = 0 mais perto de `tau_alvo` (anos). Serve para escolher
    uma viga de exemplo que despassiva um pouco antes do reparo planejado."""
    us = np.linspace(0.0005, 0.9995, 2000)
    G = np.minimum.accumulate(nuvem.curves(us), axis=1)
    td = primeiro_cruzamento(nuvem.tau, G, 0.0)
    ok = np.isfinite(td)
    return float(us[ok][np.argmin(np.abs(td[ok] - tau_alvo))])


def trajetoria_viga(g_lim, nuv_orig, nuv_rep, u_ciclos, pol: Politica = Politica()):
    """Uma viga ao longo do tempo sob o cronograma de projeto (regra B: espera a data planejada).

    `u_ciclos[k]` é o quantil da viga no ciclo k (0 = concreto original, k>=1 = argamassa).
    Devolve os ciclos (trajetória real, margem de projeto, instante de despassivação) e os reparos."""
    tau = nuv_orig.tau
    dt_plan = [intervalo_planejado(nuv_orig, g_lim, pol), intervalo_planejado(nuv_rep, g_lim, pol)]
    t0, ciclos, reparos = 0.0, [], []
    for k, u in enumerate(u_ciclos):
        nuv, tau_p = (nuv_orig, dt_plan[0]) if k == 0 else (nuv_rep, dt_plan[1])
        G = np.minimum.accumulate(nuv.curves(np.array([u]))[0])
        gd = margem_de_projeto(nuv, pol.q_projeto)
        tau_d = primeiro_cruzamento(tau, G[None, :], 0.0)[0]
        dur = min(tau_p, pol.T - t0)
        ciclos.append(dict(k=k, t0=t0, dur=dur, tau=tau, G=G, gd=gd, tau_d=tau_d, u=u))
        if t0 + dur >= pol.T - 1e-9:
            break
        despassivou = tau_d <= dur
        reparos.append(dict(k=k + 1, t=t0 + dur, tipo="corretivo" if despassivou else "preventivo",
                            g=float(np.interp(dur, tau, G)), anos_desp=max(dur - tau_d, 0.0)))
        t0 += dur
    else:
        raise ValueError("u_ciclos curto demais para cobrir o horizonte")
    return dict(ciclos=ciclos, reparos=reparos, dt_plan=dt_plan)


def sortear_aleatorios(M, pol: Politica, prop: Propagacao, seed=1):
    """Números aleatórios comuns: use o MESMO dicionário em todas as avaliações de g_lim."""
    r = np.random.default_rng(seed)
    s = np.sqrt(np.log(1.0 + prop.i_corr_cov ** 2))
    mu = np.log(prop.i_corr_med) - 0.5 * s ** 2
    return dict(u=r.uniform(0.0005, 0.9995, (M, pol.k_max)),
                i_corr=np.exp(mu + s * r.standard_normal((M, pol.k_max))))


# ----------------------------------------------------------------------------------------------
# 4. Simulação da política e função objetivo
# ----------------------------------------------------------------------------------------------
def simular_politica(g_lim, nuv_orig, nuv_rep, custos: Custos = Custos(), prop: Propagacao = Propagacao(),
                     pol: Politica = Politica(), M=20_000, seed=1, aleatorios=None):
    """Monte Carlo de M vigas ao longo de pol.T anos sob o cronograma de projeto definido por g_lim.

    Cada ciclo (material + quantil u + corrente i_corr sorteados) termina no PRIMEIRO de:
      - reparo planejado   (tau_p, do cronograma de projeto)  -> custo rep (se g>0) ou corr (se já despassivada)
      - fissura + resposta (tau_c = tau_d + x_crack/(F i) + atraso) -> custo crack, reinicia
      - falha estrutural   (tau_s = tau_d + x_struct/(F i))    -> custo struct, reinicia
      - fim do horizonte
    onde tau_d é o instante em que a trajetória REAL cruza g = 0.
    Depois de qualquer reparo, a viga reinicia com a argamassa (nuv_rep), idade zero.
    """
    tau = nuv_orig.tau
    d = 1.0 / (1.0 + custos.taxa)
    alea = aleatorios or sortear_aleatorios(M, pol, prop, seed)
    U, I = alea["u"], alea["i_corr"]
    M = U.shape[0]

    dt_plan = [intervalo_planejado(nuv_orig, g_lim, pol), intervalo_planejado(nuv_rep, g_lim, pol)]
    lag_c = prop.x_crack / (FARADAY * I) + prop.atraso_resposta          # (M, k_max)
    lag_s = prop.x_struct / (FARADAY * I)

    t0 = np.zeros(M)
    ativo = np.ones(M, bool)
    N = {k: np.zeros(M) for k in ("rep", "corr", "crack", "struct")}
    custo = np.zeros(M)
    anos_desp = np.zeros(M)
    desp_alguma_vez = np.zeros(M, bool)

    for k in range(pol.k_max):
        idx = np.where(ativo)[0]
        if idx.size == 0:
            break
        nuv, tau_p = (nuv_orig, dt_plan[0]) if k == 0 else (nuv_rep, dt_plan[1])
        G = np.minimum.accumulate(nuv.curves(U[idx, k]), axis=1)
        tau_d = primeiro_cruzamento(tau, G, 0.0)
        tau_c = tau_d + lag_c[idx, k]
        tau_s = tau_d + lag_s[idx, k]
        resto = pol.T - t0[idx]

        cand = np.column_stack([resto, np.full(idx.size, tau_p), tau_c, tau_s])
        ev = cand.argmin(axis=1)                     # 0 fim, 1 planejado, 2 fissura, 3 estrutural
        dur = cand[np.arange(idx.size), ev]
        t_ev = t0[idx] + dur
        desc = d ** t_ev

        desp_alguma_vez[idx] |= tau_d <= dur
        anos_desp[idx] += np.clip(dur - tau_d, 0.0, None)

        plan = ev == 1
        prev = plan & (tau_d > dur)                  # g > 0 no instante do reparo
        corr = plan & ~prev
        crack, struct = ev == 2, ev == 3
        fim = ev == 0

        N["rep"][idx] += prev
        N["corr"][idx] += corr
        N["crack"][idx] += crack
        N["struct"][idx] += struct
        custo[idx] += desc * (custos.rep * prev + custos.corr * corr
                              + custos.crack * crack + custos.struct * struct)
        custo[idx] += custos.valor_terminal * (d ** pol.T) * (fim & (tau_d <= dur))

        t0[idx] = t_ev
        ativo[idx[fim]] = False

    n_falha = N["crack"] + N["struct"]
    return dict(
        g_lim=g_lim, dt_plan_orig=dt_plan[0], dt_plan_rep=dt_plan[1],
        custo=custo.mean(), custo_se=custo.std(ddof=1) / np.sqrt(M),
        E_Nrep=(N["rep"] + N["corr"]).mean(), E_Nprev=N["rep"].mean(), E_Ncorr_plan=N["corr"].mean(),
        E_Ncrack=N["crack"].mean(), E_Nstruct=N["struct"].mean(), E_Nfalha=n_falha.mean(),
        P_falha_servico=(n_falha >= 1).mean(), P_struct=(N["struct"] >= 1).mean(),
        P_desp=desp_alguma_vez.mean(), E_anos_desp=anos_desp.mean(),
    )


def custo_total(g_lim, nuv_orig, nuv_rep, **kw):
    """Função objetivo escalar para scipy.optimize / varredura: E[C_T](g_lim)."""
    return simular_politica(g_lim, nuv_orig, nuv_rep, **kw)["custo"]


def varrer_glim(grade, nuv_orig, nuv_rep, **kw):
    """Varredura em g_lim com os mesmos números aleatórios. Retorna lista de dicts (use pd.DataFrame)."""
    M = kw.pop("M", 20_000)
    pol = kw.get("pol", Politica())
    prop = kw.get("prop", Propagacao())
    alea = sortear_aleatorios(M, pol, prop, kw.pop("seed", 1))
    return [simular_politica(g, nuv_orig, nuv_rep, aleatorios=alea, **kw) for g in grade]


# ----------------------------------------------------------------------------------------------
# 5. Teste de sanidade com nuvem sintética
# ----------------------------------------------------------------------------------------------
if __name__ == "__main__":
    import pandas as pd
    pd.set_option("display.width", 200)
    tau = np.linspace(0, 100, 201)
    orig = NuvemSintetica(tau, k_med=3.44)
    rep = NuvemSintetica(tau, k_med=2.5)

    print("Conferência com o slide 01_policy (g_lim = 6): Δt1 e Δt2 esperados 10,4 e 19,5 anos")
    r = simular_politica(6.0, orig, rep, M=2000)
    print(f"  obtido: Δt1 = {r['dt_plan_orig']:.1f}, Δt2 = {r['dt_plan_rep']:.1f}\n")

    grade = [0, 1, 2, 3, 4, 5, 6, 8, 10, 12, 15]
    cols = ["g_lim", "custo", "E_Nrep", "E_Ncrack", "E_Nstruct", "P_desp", "P_struct", "E_anos_desp"]

    print("A) Problema da apresentação (falha = g <= 0, c_fail = 0,5 C0, sem propagação)")
    df = pd.DataFrame(varrer_glim(grade, orig, rep, prop=Propagacao.desligada()))
    print(df[cols].round(3).to_string(index=False), "\n")

    print("B) Com propagação: fissura (0,5 C0) e falha estrutural (5 C0); resposta 5 anos após a fissura")
    df = pd.DataFrame(varrer_glim(grade, orig, rep, prop=Propagacao(atraso_resposta=5.0)))
    print(df[cols].round(3).to_string(index=False))
