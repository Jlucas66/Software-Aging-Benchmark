"""Analise de software aging sobre os resultados do benchmark (teste de Mann-Kendall).

Le os resultados ja gravados (nao depende do jogo nem do orquestrador), prepara cada
serie (descarta aquecimento, separa as execucoes do jogo quando houve reinicio, agrega
por janela de tempo) e aplica bench.mk_stats.mann_kendall em cada metrica.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from .dataset import TestResult
from .mk_stats import MIN_POINTS, mann_kendall

# Direcao esperada quando ha envelhecimento:
#   "aumento"  = a metrica piora quando cresce (memoria, tempo de frame)
#   "queda"    = a metrica piora quando cai (FPS)
#   None       = metrica de contexto (temperatura, clock...): explica a causa, nao e aging
METRICS = {
    # Mesma ordem e mesmas 22 variaveis dos graficos do relatorio (report.VARIABLES).
    # desempenho
    "fps":              ("FPS", "queda",   "FPS (renderizado)"),
    "fps_exibido":      ("FPS", "queda",   "FPS exibido (Frame Generation)"),
    "frametime_p99_ms": ("ms",  "aumento", "Tempo de frame p99 (travadas)"),
    "gpu_time_ms":      ("ms",  "aumento", "Tempo de GPU por frame"),
    "game_thread_ms":   ("ms",  "aumento", "Tempo da game thread"),
    "render_thread_ms": ("ms",  "aumento", "Tempo da render thread"),
    # recursos que o jogo prende ao longo do tempo
    "proc_mem_mb":      ("MB",  "aumento", "Memória física do jogo (Working Set)"),
    "proc_private_mb":  ("MB",  "aumento", "Memória privada do jogo (Private Bytes)"),
    "proc_threads":     ("",    "aumento", "Threads do jogo"),
    "proc_handles":     ("",    "aumento", "Handles abertos pelo jogo"),
    "proc_cpu_pct":     ("%",   "aumento", "CPU usada pelo jogo"),
    # contexto: ajudam a separar aging de aquecimento/limite de potencia/outros programas
    "cpu_total_pct":    ("%",   None,      "Uso total da CPU"),
    "cpu_nucleo_max_pct": ("%", None,      "Núcleo de CPU mais ocupado"),
    "outros_cpu_pct":   ("%",   None,      "CPU usada pelos outros processos"),
    "ram_mb":           ("MB",  "aumento", "RAM usada (sistema)"),
    "vram_mb":          ("MB",  "aumento", "VRAM usada"),
    "gpu_util_pct":     ("%",   None,      "Uso da GPU"),
    "gpu_temp_c":       ("°C",  None,      "Temperatura da GPU"),
    "gpu_clock_mhz":    ("MHz", None,      "Clock da GPU"),
    "gpu_power_w":      ("W",   None,      "Potência da GPU"),
    "throttle_power":   ("fração do tempo", None, "Redução de clock por energia"),
    "throttle_thermal": ("fração do tempo", None, "Redução de clock por temperatura"),
}
# Colunas do CSV que nao sao variaveis medidas. Qualquer outra coluna numerica que nao esteja
# em METRICS (ex.: uma coluna nova no futuro) tambem e analisada, como "personalizada".
NOT_VARIABLES = {"timestamp_utc", "horas", "execucao"}
CONSOLE_METRICS = ["proc_private_mb", "proc_mem_mb", "proc_handles", "proc_threads", "vram_mb",
                   "fps", "fps_exibido", "frametime_p99_ms"]
PER_IMAGE = 6   # graficos por imagem (3 linhas x 2 colunas), como em report.plot_all_variables


@dataclass
class Params:
    window: str = "5min"          # "0" = sem agregacao
    warmup_min: float = 30.0      # descartado no inicio de cada trecho
    alpha: float = 0.05
    method: str = "hamed_rao"     # qual teste decide: "hamed_rao" ou "original"
    max_lag: int | None = None
    metrics: list[str] | None = None   # None = todas as variaveis do CSV

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class TestData:
    label: str
    session: str
    test_id: int
    test_name: str
    df: pd.DataFrame
    t0: pd.Timestamp | None
    segments: list[tuple[pd.Timestamp, pd.Timestamp]]
    restarts: int


# ----------------------------------------------------------------------------- leitura

def split_segments(times: pd.Series, gap_s: float | None = None):
    """Separa em trechos continuos pelo buraco nas amostras (usado so com --csv)."""
    if times is None or len(times) == 0:
        return []
    dt = times.diff().dt.total_seconds()
    if gap_s is None:
        median = float(dt.median()) if len(dt) > 1 and dt.notna().any() else 5.0
        gap_s = max(60.0, 10.0 * median)
    breaks = list(np.where(dt > gap_s)[0])
    starts = [0] + breaks
    ends = [b - 1 for b in breaks] + [len(times) - 1]
    return [(times.iloc[s], times.iloc[e]) for s, e in zip(starts, ends)]


def from_result(result: TestResult, label: str) -> TestData:
    """Cada execucao do jogo vira um trecho (um reinicio zera a memoria do processo)."""
    df = result.df
    if df.empty:
        return TestData(label, result.session, result.id, result.name, df, None, [], 0)
    # inicio do teste = momento da 1a amostra menos as horas que ja tinham passado
    t0 = df["timestamp_utc"].iloc[0] - pd.Timedelta(hours=float(df["horas"].iloc[0]))
    segments = [(g["timestamp_utc"].iloc[0], g["timestamp_utc"].iloc[-1])
                for _, g in df.groupby("execucao", sort=True)]
    return TestData(label, result.session, result.id, result.name, df, t0, segments, max(0, len(segments) - 1))


# ----------------------------------------------------------------------------- preparo

def prepare_series(df: pd.DataFrame, column: str, segments, t0, params: Params, time_col="timestamp_utc"):
    """Devolve lista de (rotulo_trecho, horas, valores) ja sem aquecimento e agregada."""
    out = []
    values = pd.to_numeric(df[column], errors="coerce")
    data = pd.DataFrame({"t": df[time_col], "v": values}).dropna()
    for k, (start, end) in enumerate(segments, start=1):
        cut = start + pd.Timedelta(minutes=params.warmup_min)
        seg = data[(data["t"] >= cut) & (data["t"] <= end)]
        if seg.empty:
            continue
        if params.window not in ("0", "", "none", "nenhuma"):
            seg = (seg.set_index("t")["v"].resample(params.window, origin="start").mean()
                   .dropna().reset_index())
            seg.columns = ["t", "v"]
        hours = (seg["t"] - t0).dt.total_seconds().to_numpy() / 3600.0
        out.append((f"execucao {k}", hours, seg["v"].to_numpy(dtype=float)))
    return out


def _row_base(test: TestData, metric: str, unit: str, direction, desc: str, segment: str):
    return {
        "rotulo": test.label, "sessao": test.session, "teste_id": test.test_id, "teste": test.test_name,
        "trecho": segment, "metrica": metric, "descricao": desc, "unidade": unit,
        "tipo": "contexto" if direction is None else ("envelhecimento" if direction else "personalizada"),
        "reinicios_no_teste": test.restarts,
    }


def analyze_one(hours: np.ndarray, values: np.ndarray, params: Params, direction) -> dict:
    if len(values) < MIN_POINTS:
        return {"n": len(values), "sinal_de_envelhecimento": "dados insuficientes"}
    if np.ptp(values) == 0:  # valor nunca mudou (ex.: numero de threads fixo)
        return {"n": len(values), "horas_analisadas": round(float(hours.max() - hours.min()), 3),
                "tendencia_original": "constante", "tendencia_hamed_rao": "constante",
                "tendencia_decisao": "constante", "sen_por_hora": 0.0, "sen_intercepto": float(values[0]),
                "valor_inicial_sen": float(values[0]), "variacao_total": 0.0, "variacao_pct": 0.0,
                "p_original": float("nan"), "p_hamed_rao": float("nan"),
                "sinal_de_envelhecimento": "contexto" if direction is None else "nao"}
    r = mann_kendall(values, hours, alpha=params.alpha, max_lag=params.max_lag)
    decision = r.trend_hr if params.method == "hamed_rao" else r.trend
    if params.method == "hamed_rao" and not math.isfinite(r.z_hr):
        decision = "correcao invalida"
    span_h = float(hours.max() - hours.min())
    start_value = r.sen_intercept + r.sen_slope * float(hours.min())
    total = r.sen_slope * span_h
    pct = 100.0 * total / abs(start_value) if abs(start_value) > 1e-9 else float("nan")

    if direction is None:
        signal = "contexto"
    elif direction == "":
        signal = "-"
    elif decision == "sem tendencia":
        signal = "nao"
    elif decision in ("crescente", "decrescente"):
        worse = (direction == "aumento" and decision == "crescente") or (direction == "queda" and decision == "decrescente")
        signal = "sim" if worse else "nao (melhora)"
    else:
        signal = "indeterminado"

    return {
        "n": r.n, "horas_analisadas": round(span_h, 3), "S": r.s, "tau": r.tau,
        "z_original": r.z, "p_original": r.p, "tendencia_original": r.trend,
        "z_hamed_rao": r.z_hr, "p_hamed_rao": r.p_hr, "tendencia_hamed_rao": r.trend_hr,
        "fator_hamed_rao": r.hr_factor, "lags_significativos": r.hr_significant_lags,
        "tendencia_decisao": decision,
        "sen_por_hora": r.sen_slope, "sen_ic_inferior": r.sen_ci_low, "sen_ic_superior": r.sen_ci_high,
        "sen_intercepto": r.sen_intercept, "sen_metodo": r.sen_method,
        "valor_inicial_sen": start_value, "variacao_total": total, "variacao_pct": pct,
        "sinal_de_envelhecimento": signal,
    }


def metric_info(metric: str):
    """(unidade, direcao, descricao); colunas fora de METRICS viram "personalizada"."""
    return METRICS.get(metric, ("", "", metric))


def metrics_of(df: pd.DataFrame, params: Params) -> list[str]:
    """Variaveis a analisar: as pedidas em --metricas ou todas as colunas medidas do CSV."""
    if params.metrics:
        return list(params.metrics)
    extra = [c for c in df.columns if c not in METRICS and c not in NOT_VARIABLES
             and pd.to_numeric(df[c], errors="coerce").notna().any()]
    return list(METRICS) + extra


def analyze_test(test: TestData, params: Params) -> tuple[list[dict], dict]:
    """Analisa todas as variaveis de um teste. Devolve (linhas, series_para_grafico).

    Toda variavel aparece no resultado: as que nao tem amostras (ex.: fps_exibido sem
    Frame Generation, game_thread_ms no Wukong) ficam com sinal "sem dados".
    """
    rows, plot_data = [], {}
    if test.t0 is None:
        return rows, plot_data
    df = test.df
    for metric in metrics_of(df, params):
        unit, direction, desc = metric_info(metric)
        numeric = pd.to_numeric(df[metric], errors="coerce") if metric in df else None
        parts = prepare_series(df, metric, test.segments, test.t0, params) \
            if numeric is not None and numeric.notna().any() else []
        full = _row_base(test, metric, unit, direction, desc, "completo")
        if not parts:
            full.update({"n": 0, "sinal_de_envelhecimento": "sem dados"})
            rows.append(full)
            plot_data[metric] = None
            continue
        hours = np.concatenate([p[1] for p in parts])
        values = np.concatenate([p[2] for p in parts])
        full.update(analyze_one(hours, values, params, direction))
        rows.append(full)
        seg_rows = []
        if len(parts) > 1:  # houve reinicio: analisa cada trecho tambem
            for name, h, v in parts:
                row = _row_base(test, metric, unit, direction, desc, name)
                row.update(analyze_one(h, v, params, direction))
                rows.append(row)
                seg_rows.append(row)
        plot_data[metric] = (parts, full, seg_rows)
    return rows, plot_data


def analyze_csv(path: Path, time_col: str, columns: list[str], label: str, params: Params):
    """Analisa um CSV qualquer (ex.: o seu proprio script de monitoramento)."""
    df = pd.read_csv(path)
    if time_col not in df:
        raise SystemExit(f"Coluna de tempo '{time_col}' nao existe em {path.name}. Colunas: {', '.join(df.columns)}")
    if pd.api.types.is_numeric_dtype(df[time_col]):  # segundos desde o inicio
        df[time_col] = pd.Timestamp("2000-01-01", tz="UTC") + pd.to_timedelta(df[time_col], unit="s")
    else:
        df[time_col] = pd.to_datetime(df[time_col], utc=True, format="mixed")
    df = df.sort_values(time_col).reset_index(drop=True)
    segments = split_segments(df[time_col])
    t0 = df[time_col].iloc[0]
    fake = TestData(label=label, session=path.parent.name, test_id=0, test_name=path.stem, df=df,
                    t0=t0, segments=segments, restarts=max(0, len(segments) - 1))
    rows = []
    for col in columns:
        if col not in df:
            print(f"  aviso: coluna '{col}' nao existe em {path.name}")
            continue
        parts = prepare_series(df, col, segments, t0, params, time_col=time_col)
        if not parts:
            continue
        row = _row_base(fake, col, "", "", col, "completo")
        row.update(analyze_one(np.concatenate([p[1] for p in parts]), np.concatenate([p[2] for p in parts]), params, ""))
        rows.append(row)
    return rows


# ----------------------------------------------------------------------------- saidas

def comparison_table(results: pd.DataFrame) -> pd.DataFrame | None:
    """Uma linha por (teste, metrica) e colunas lado a lado para cada rotulo (ex.: windows x linux)."""
    full = results[results["trecho"] == "completo"]
    if full["rotulo"].nunique() < 2:
        return None
    keep = ["tendencia_decisao", "p_hamed_rao", "p_original", "sen_por_hora", "variacao_pct", "sinal_de_envelhecimento"]
    pivot = full.pivot_table(index=["teste_id", "teste", "metrica", "unidade"], columns="rotulo",
                             values=keep, aggfunc="first")
    pivot.columns = [f"{rot}_{col}" for col, rot in pivot.columns]
    ordered = sorted(pivot.columns, key=lambda c: (c.split("_", 1)[0], keep.index(c.split("_", 1)[1])))
    return pivot[ordered].reset_index()


def summary_table(results: pd.DataFrame) -> pd.DataFrame:
    """Uma linha por variavel e duas colunas por teste (tendencia e Sen/h): facil de comparar
    os testes entre si (ex.: 01_sem_dlss x 02_dlss x 07_fsr)."""
    full = results[results["trecho"] == "completo"].copy()
    # coluna = teste; se o mesmo teste aparece em mais de uma sessao, acrescenta a sessao
    full["coluna"] = full["teste"].astype(str)
    if full["rotulo"].nunique() > 1:
        full["coluna"] = full["rotulo"].astype(str) + " " + full["coluna"]
    dup = full.groupby("coluna")["sessao"].transform("nunique") > 1
    full.loc[dup, "coluna"] = full.loc[dup, "coluna"] + " (" + full.loc[dup, "sessao"].astype(str) + ")"
    if "tendencia_decisao" not in full:
        full["tendencia_decisao"] = np.nan
    if "sen_por_hora" not in full:
        full["sen_por_hora"] = np.nan
    full["tendencia"] = full["tendencia_decisao"].fillna(full["sinal_de_envelhecimento"])
    order = list(dict.fromkeys(full["metrica"]))
    info = full.drop_duplicates("metrica").set_index("metrica")[["descricao", "unidade", "tipo"]]
    wide = full.pivot_table(index="metrica", columns="coluna", values=["tendencia", "sen_por_hora"],
                            aggfunc="first", dropna=False)
    wide.columns = [f"{col} | {'Sen/h' if val == 'sen_por_hora' else 'tendencia'}" for val, col in wide.columns]
    wide = wide[sorted(wide.columns)]
    return info.join(wide).reindex(order).reset_index()


def fmt_p(p) -> str:
    if p is None or (isinstance(p, float) and not math.isfinite(p)):
        return "n/d"
    return "<1e-300" if p == 0 else (f"{p:.3f}" if p >= 0.001 else f"{p:.1e}")


def console_summary(results: pd.DataFrame, params: Params) -> str:
    lines = []
    full = results[results["trecho"] == "completo"]
    p_col = "p_hamed_rao" if params.method == "hamed_rao" else "p_original"

    def fmt_row(name: str, r) -> str:
        if r["sinal_de_envelhecimento"] in ("dados insuficientes", "sem dados"):
            return f"   {name:<18} {r['sinal_de_envelhecimento']} (n={r['n']})"
        if r["tendencia_decisao"] == "constante":
            return f"   {name:<18} constante ({r['valor_inicial_sen']:g} {r['unidade']})"
        return (f"   {name:<18} {r['tendencia_decisao']:<14} p={fmt_p(r[p_col]):<8} "
                f"Sen={r['sen_por_hora']:+.4g} {r['unidade']}/h ({r['variacao_pct']:+.2f}% em {r['horas_analisadas']:.1f} h)"
                f"  -> envelhecimento: {r['sinal_de_envelhecimento']}")

    for (label, test_id, test), grp in full.groupby(["rotulo", "teste_id", "teste"], sort=True):
        restarts = int(grp["reinicios_no_teste"].iloc[0])
        lines.append(f"\n[{label}] {test}" + (
            f"  (atencao: {restarts} reinicio(s); o reinicio zera a memoria, entao o resultado"
            f" de cada execucao e o mais confiavel)" if restarts else ""))
        segs = results[(results["rotulo"] == label) & (results["teste"] == test) & (results["trecho"] != "completo")]
        main = [m for m in CONSOLE_METRICS if m in set(grp["metrica"])]
        others = [m for m in grp["metrica"] if m not in CONSOLE_METRICS]
        for k, metric in enumerate(main + others):
            if k == len(main) and others:
                lines.append("   -- demais variaveis --")
            r = grp[grp["metrica"] == metric]
            if r.empty:
                continue
            lines.append(fmt_row(metric, r.iloc[0]))
            if restarts and metric in CONSOLE_METRICS:
                for _, sr in segs[segs["metrica"] == metric].iterrows():
                    lines.append("  " + fmt_row(f"  {sr['trecho']}", sr))
        clock = grp[grp["metrica"] == "gpu_clock_mhz"]
        temp = grp[grp["metrica"] == "gpu_temp_c"]
        if not clock.empty and clock.iloc[0]["tendencia_decisao"] == "decrescente":
            lines.append(f"   ! clock da GPU em queda ({clock.iloc[0]['variacao_pct']:+.2f}%): perda de FPS pode ser termica/potencia, nao aging.")
        if not temp.empty and temp.iloc[0]["tendencia_decisao"] == "crescente":
            lines.append(f"   ! temperatura da GPU subindo ({temp.iloc[0]['variacao_total']:+.1f} °C no periodo).")
    return "\n".join(lines)


def plot_test(test: TestData, plot_data: dict, out_prefix: Path, params: Params) -> list[Path]:
    """Um grafico por variavel (media por janela + reta de Sen), 6 por imagem:
    <out_prefix>_1.png, _2.png, ... Variaveis sem dados aparecem como "sem dados"."""
    from .report import INK, MUTED, SERIES, plt  # mesmo estilo dos outros graficos
    metrics = list(plot_data)
    if not metrics:
        return []
    p_key = "p_hamed_rao" if params.method == "hamed_rao" else "p_original"
    method = "Hamed-Rao" if params.method == "hamed_rao" else "original"
    pages = [metrics[i:i + PER_IMAGE] for i in range(0, len(metrics), PER_IMAGE)]
    paths = []
    for n, page in enumerate(pages, start=1):
        fig, axes = plt.subplots(3, 2, figsize=(12, 11), squeeze=False)
        for ax, metric in zip(axes.flat, page):
            unit, _, desc = metric_info(metric)
            ax.set_title(f"{desc} ({unit})" if unit else desc, pad=16)
            ax.set_xlabel("Horas desde o início do teste")
            if plot_data[metric] is None:
                ax.text(0.5, 0.5, "sem dados", transform=ax.transAxes, ha="center", va="center", color=MUTED)
                ax.set_xticks([]); ax.set_yticks([])
                continue
            parts, res, seg_rows = plot_data[metric]
            for k, (_, h, v) in enumerate(parts):
                ax.plot(h, v, color=SERIES[0], lw=1.2, label="Média por janela" if k == 0 else None)
            # Sem reinicio: uma reta de Sen. Com reinicio: uma reta por trecho (o reinicio
            # zera o estado do jogo, entao uma reta unica atravessando o salto engana).
            fits = [(res, parts[0][1].min(), parts[-1][1].max())] if not seg_rows else \
                   [(r, h.min(), h.max()) for r, (_, h, _) in zip(seg_rows, parts)]
            drawn = False
            for r, h0, h1 in fits:
                if math.isfinite(r.get("sen_por_hora", float("nan"))):
                    hh = np.array([h0, h1])
                    ax.plot(hh, r["sen_intercepto"] + r["sen_por_hora"] * hh, color=SERIES[1], lw=1.6,
                            ls="--", label=None if drawn else "Inclinação de Sen")
                    drawn = True
            if not seg_rows and res.get("tendencia_decisao") == "constante":
                info = "constante"
            elif not seg_rows and math.isfinite(res.get("sen_por_hora", float("nan"))):
                pct = res["variacao_pct"]
                info = (f"{res['tendencia_decisao']} · p={fmt_p(res[p_key])} · "
                        f"Sen {res['sen_por_hora']:+.3g} {unit}/h"
                        + (f" · {pct:+.2f}% no período" if math.isfinite(pct) else ""))
            elif seg_rows:
                info = "por execução: " + " | ".join(
                    f"{r.get('tendencia_decisao', 'n/d')} {r.get('sen_por_hora', float('nan')):+.3g} {unit}/h" for r in seg_rows)
            else:
                info = res.get("sinal_de_envelhecimento", "dados insuficientes")
            if metric.startswith("throttle_"):
                ax.set_ylim(-0.05, 1.05)
            ax.text(0.0, 1.015, info, transform=ax.transAxes, va="bottom", ha="left", fontsize=8, color=MUTED)
            ax.legend(loc="best")
        for ax in list(axes.flat)[len(page):]:
            ax.set_visible(False)
        fig.suptitle(f"{test.label} · {test.test_name} · Mann-Kendall ({method}), janela {params.window}, "
                     f"aquecimento {params.warmup_min:g} min descartado ({n}/{len(pages)})",
                     x=0.01, ha="left", color=INK, fontsize=12, fontweight="bold")
        fig.tight_layout(rect=(0, 0, 1, 0.95))
        path = out_prefix.with_name(f"{out_prefix.name}_{n}.png")
        fig.savefig(path, dpi=130)
        plt.close(fig)
        paths.append(path)
    return paths
