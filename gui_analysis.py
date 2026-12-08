#!/usr/bin/env python3
"""
gui_analysis.py
Módulo standalone para análisis rápido de metadata de cámaras trampa.
- Dashboard 3x2 con 6 gráficos (Pie, Acumulación, Time Series, Heatmap, Rose, Rayleigh)
- Panel lateral con filtros dinámicos: fuente, sitio, especie, rango de fechas
- Eventos independientes: se agrupan videos consecutivos de la misma especie en la misma
  cámara (cadena continua, tiempo mínimo entre eventos configurable, 30 min por defecto)
- Binning temporal configurable (24 h por defecto), anclado a las 00:00 de la primera fecha
- Colores de especie consistentes entre gráficos
- Controles de propiedades: grosor de línea y tamaño de fuente
- Click en mini-gráfico abre ventana ampliada con export PNG y tabla (.xlsx)
- Exportar todas las tablas a un único .xlsx con hoja por gráfico
- Fecha en formato YYYY-MM-DD
Dependencias: pandas, matplotlib, openpyxl, tkinter, config_utils
"""
import os
import json
from datetime import datetime, date
import math
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
import matplotlib.dates as mdates
from matplotlib import pyplot as plt
from config_utils import load_config

# ---------------------------
# Helpers
# ---------------------------
def safe_load_json(path):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return []

def parse_recorded_at(x):
    if pd.isna(x): return pd.NaT
    if isinstance(x, (int, float)):
        try: return pd.to_datetime(x)
        except Exception: return pd.NaT
    try: return pd.to_datetime(x)
    except Exception:
        try: return pd.to_datetime(x, format="%Y-%m-%d %H:%M:%S")
        except Exception: return pd.NaT

def extract_species_list(tags_field):
    if isinstance(tags_field, list): return [t for t in tags_field if t]
    if isinstance(tags_field, str): return [t.strip() for t in tags_field.split(",") if t.strip()]
    return []

def hours_to_radians(hours):
    return np.deg2rad(np.array(hours) * 15.0)

def radians_to_hours(theta):
    theta = np.asarray(theta, dtype=float)
    theta = theta % (2 * np.pi)
    return (theta * 12.0 / np.pi) % 24.0

def human_date(d: date):
    return d.strftime("%Y-%m-%d")

# ---------------------------
# Analysis GUI
# ---------------------------
class AnalysisGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Análisis rápido - Cámaras Trampa")
        self.geometry("1200x800")
        self.config_data = load_config()
        self.output_folder = self.config_data["General"].get("output_folder")
        os.makedirs(self.output_folder, exist_ok=True)

        self.linewidth = tk.DoubleVar(value=2.0)
        self.fontsize = tk.IntVar(value=10)
        self.data_source = tk.StringVar(value="todo")
        self.bin_hours = tk.IntVar(value=24)
        self.min_gap_min = tk.IntVar(value=30)
        self._last_bin = 24
        self._last_gap = 30

        consolidated_path = os.path.join(self.output_folder, "consolidated", "all_sessions_metadata.json")
        raw = safe_load_json(consolidated_path)
        self.df_videos = self._build_dataframe(raw)

        # Ancla de bins: 00:00 de la primera fecha del dataset completo
        self.bin_anchor = None
        if not self.df_videos.empty and 'recorded_at_dt' in self.df_videos.columns:
            valid_dt = self.df_videos['recorded_at_dt'].dropna()
            if not valid_dt.empty:
                self.bin_anchor = valid_dt.min().normalize()

        self.df_original = self._compute_events(self.df_videos, self.min_gap_min.get())
        self.df = self.df_original.copy()

        self.unique_dates = []
        self.date_min_idx = tk.IntVar(value=0)
        self.date_max_idx = tk.IntVar(value=0)
        self.selected_sites = []
        self.selected_species = []

        self.figures = [None] * 6
        self.canvases = [None] * 6
        self.plot_frames = []

        self._build_ui()
        self._apply_data_source()
        self.protocol("WM_DELETE_WINDOW", self._back_to_main)

    def _build_dataframe(self, raw_list):
        if not raw_list: return pd.DataFrame()
        rows = []
        for entry in raw_list:
            if entry.get("ui", {}).get("is_excluded", False):
                continue
            cls = entry.get("classification", {})
            meta = entry.get("metadata", {})
            sess = entry.get("session", {})
            ui = entry.get("ui", {})
            species = cls.get("species", [])
            if not species: species = ["_BLANK_"]
            rows.append({
                "session_id": sess.get("session_id", ""),
                "site": meta.get("site", ""),
                "camera": meta.get("camera", ""),
                "recorded_at": meta.get("recorded_at", ""),
                "species": species,
                "is_excluded": ui.get("is_excluded", False)
            })
        df = pd.DataFrame(rows)
        if df.empty: return df
        df["recorded_at_dt"] = pd.to_datetime(df["recorded_at"], errors="coerce")
        df["recorded_date"] = df["recorded_at_dt"].dt.date
        df["recorded_hour"] = df["recorded_at_dt"].dt.hour
        df_exploded = df.explode("species")
        if "species" not in df_exploded.columns:
            df_exploded["species"] = np.nan
        return df_exploded

    # ---------------------------
    # Eventos independientes, binning y colores
    # ---------------------------
    def _compute_events(self, df_videos, gap_minutes):
        """
        Agrupa videos en eventos por (sitio, cámara, especie).
        Cadena continua: un video inicia un evento nuevo si pasaron >= gap_minutes
        desde el video anterior de esa misma cámara y especie.
        gap_minutes = 0 equivale a contar cada video como un evento.
        Devuelve una fila por evento (la del primer video) con la columna n_videos.
        """
        if df_videos is None or df_videos.empty or 'recorded_at_dt' not in df_videos.columns:
            return pd.DataFrame()
        df = df_videos.dropna(subset=['recorded_at_dt', 'species']).copy()
        if df.empty:
            return df
        df['site'] = df['site'].fillna('')
        df['camera'] = df['camera'].fillna('')
        keys = ['site', 'camera', 'species']
        df = df.sort_values(keys + ['recorded_at_dt'], kind='mergesort').reset_index(drop=True)
        diff = df.groupby(keys, sort=False)['recorded_at_dt'].diff()
        new_event = diff.isna() | (diff >= pd.Timedelta(minutes=max(0, int(gap_minutes))))
        df['event_id'] = new_event.cumsum()
        df['n_videos'] = df.groupby('event_id')['event_id'].transform('size')
        events = df[new_event].drop(columns=['event_id']).reset_index(drop=True)
        return events

    def _add_bins(self, df):
        df = df.copy()
        if df.empty or self.bin_anchor is None or 'recorded_at_dt' not in df.columns:
            df['bin_start'] = pd.Series(dtype='datetime64[ns]')
            return df
        bin_td = pd.Timedelta(hours=max(1, int(self.bin_hours.get())))
        idx = (df['recorded_at_dt'] - self.bin_anchor) // bin_td
        df['bin_start'] = self.bin_anchor + idx * bin_td
        return df

    def _species_color_map(self):
        base = self.df_original
        if base is None or base.empty or 'species' not in base.columns:
            return {}
        names = sorted([s for s in base['species'].dropna().unique() if s != "_BLANK_"])
        palette = []
        for name in ('tab20', 'tab20b', 'tab20c'):
            palette.extend(plt.get_cmap(name).colors)
        cmap = {sp: palette[i % len(palette)] for i, sp in enumerate(names)}
        cmap["_BLANK_"] = (0.69, 0.69, 0.69)
        return cmap

    def _on_event_params_change(self, event=None):
        try:
            gap = max(0, int(self.min_gap_min.get()))
            binh = max(1, int(self.bin_hours.get()))
        except Exception:
            return
        self.min_gap_min.set(gap)
        self.bin_hours.set(binh)
        if gap != self._last_gap:
            self._last_gap = gap
            self._last_bin = binh
            self.df_original = self._compute_events(self.df_videos, gap)
            self._set_source_df()
            self.update_plots()
        elif binh != self._last_bin:
            self._last_bin = binh
            self.update_plots()

    # ---------------------------
    # UI Construction (3x2 Grid)
    # ---------------------------
    def _build_ui(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        left = ttk.Frame(self, width=340)
        left.grid(row=0, column=0, sticky="nsw")
        left.grid_propagate(False)

        ttk.Label(left, text="Fuente de datos:").pack(anchor="w", pady=(10,0), padx=10)
        rb_frame = ttk.Frame(left)
        rb_frame.pack(anchor="w", padx=10)
        ttk.Radiobutton(rb_frame, text="Todo el JSON", variable=self.data_source, value="todo", command=self._apply_data_source).pack(anchor="w")
        ttk.Radiobutton(rb_frame, text="Última sesión", variable=self.data_source, value="ultima", command=self._apply_data_source).pack(anchor="w")

        ttk.Label(left, text="Sitios:").pack(anchor="w", pady=(10,0), padx=10)
        self.site_listbox = tk.Listbox(left, selectmode="multiple", exportselection=False, height=6)
        self.site_listbox.pack(fill="x", padx=10)
        self.site_listbox.bind("<<ListboxSelect>>", lambda e: self._on_site_select())

        ttk.Label(left, text="Especies:").pack(anchor="w", pady=(10,0), padx=10)
        self.species_listbox = tk.Listbox(left, selectmode="multiple", exportselection=False, height=6)
        self.species_listbox.pack(fill="x", padx=10)
        self.species_listbox.bind("<<ListboxSelect>>", lambda e: self._on_species_select())

        ttk.Label(left, text="Rango de fechas:").pack(anchor="w", pady=(10,0), padx=10)
        slider_frame = ttk.Frame(left)
        slider_frame.pack(fill="x", padx=10)
        self.scale_min = ttk.Scale(slider_frame, from_=0, to=0, command=lambda v: self._on_slider_change('min'))
        self.scale_min.pack(fill="x")
        self.scale_max = ttk.Scale(slider_frame, from_=0, to=0, command=lambda v: self._on_slider_change('max'))
        self.scale_max.pack(fill="x")
        self.date_label = ttk.Label(left, text="YYYY-MM-DD → YYYY-MM-DD")
        self.date_label.pack(anchor="center", pady=4)

        ttk.Label(left, text="Eventos y binning:").pack(anchor="w", pady=(10,0), padx=10)
        ev_frame = ttk.Frame(left)
        ev_frame.pack(fill="x", padx=10)
        ev_frame.columnconfigure(0, weight=1)
        ttk.Label(ev_frame, text="Binning (horas):").grid(row=0, column=0, sticky="w")
        sp_bin = ttk.Spinbox(ev_frame, from_=1, to=720, increment=1, width=6,
                             textvariable=self.bin_hours, command=self._on_event_params_change)
        sp_bin.grid(row=0, column=1, sticky="e", padx=(6,0), pady=1)
        ttk.Label(ev_frame, text="Min. entre eventos (min):").grid(row=1, column=0, sticky="w")
        sp_gap = ttk.Spinbox(ev_frame, from_=0, to=1440, increment=1, width=6,
                             textvariable=self.min_gap_min, command=self._on_event_params_change)
        sp_gap.grid(row=1, column=1, sticky="e", padx=(6,0), pady=1)
        for sp in (sp_bin, sp_gap):
            sp.bind("<Return>", self._on_event_params_change)
            sp.bind("<FocusOut>", self._on_event_params_change)

        ttk.Label(left, text="Propiedades de gráficos:").pack(anchor="w", pady=(10,0), padx=10)
        ttk.Label(left, text="Grosor de línea:").pack(anchor="w", padx=10)
        ttk.Scale(left, from_=0.5, to=5.0, variable=self.linewidth, orient="horizontal", command=lambda v: self.update_plots()).pack(fill="x", padx=10)
        ttk.Label(left, text="Tamaño de fuente:").pack(anchor="w", padx=10, pady=(6,0))
        ttk.Scale(left, from_=8, to=20, variable=self.fontsize, orient="horizontal", command=lambda v: self.update_plots()).pack(fill="x", padx=10)

        btn_frame = ttk.Frame(left)
        btn_frame.pack(fill="x", padx=10, pady=12)
        ttk.Button(btn_frame, text="Actualizar gráficos", command=self.update_plots).pack(side="left")
        ttk.Button(btn_frame, text="Exportar tablas (.xlsx)", command=self.export_all_tables).pack(side="left", padx=6)

        ttk.Button(left, text="Exportar todos PNG", command=self.export_all_pngs).pack(fill="x", padx=10)
        ttk.Button(left, text="Volver al menú principal", command=self._back_to_main).pack(fill="x", padx=10, pady=(6,10))

        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure((0,1), weight=1)
        right.rowconfigure((0,1,2), weight=1)

        titles = [
            "Frecuencia de especies",
            "Curva de acumulación",
            "Dinámica temporal",
            "Heatmap frecuencias",
            "Actividad horaria",
            "Rayleigh"
        ]
        for i in range(6):
            frame = ttk.Frame(right, relief="ridge", padding=4)
            r, c = divmod(i, 2)
            frame.grid(row=r, column=c, sticky="nsew", padx=6, pady=6)
            frame.columnconfigure(0, weight=1)
            ttk.Label(frame, text=titles[i]).pack(anchor="w")
            fig = Figure(figsize=(3.2, 2.4), dpi=95)
            canvas = FigureCanvasTkAgg(fig, master=frame)
            canvas.get_tk_widget().pack(fill="both", expand=True)
            canvas.mpl_connect('button_press_event', lambda event, idx=i: self._on_plot_click(event, idx))
            self.figures[i] = fig
            self.canvases[i] = canvas
            self.plot_frames.append(frame)

    # ---------------------------
    # Data source & Filters
    # ---------------------------
    def _set_source_df(self):
        df = self.df_original.copy()
        if self.data_source.get() == 'ultima':
            last_session_id = self.config_data.get("LastSession", {}).get("session_id")
            if last_session_id:
                df = df[df['session_id'] == last_session_id].copy()
        self.df = df

    def _apply_data_source(self):
        self._set_source_df()
        self._populate_filters()
        self.update_plots()

    def _populate_filters(self):
        if 'site' in self.df.columns:
            unique_sites = sorted([s for s in self.df['site'].dropna().unique() if s])
            self.site_listbox.delete(0, tk.END)
            for s in unique_sites: self.site_listbox.insert(tk.END, s)
        if 'species' in self.df.columns:
            unique_species = sorted([s for s in self.df['species'].dropna().unique() if s and s != "_BLANK_"])
            self.species_listbox.delete(0, tk.END)
            for sp in unique_species: self.species_listbox.insert(tk.END, sp)

        dates_col = self.df.get('recorded_date', pd.Series(dtype=object))
        dates = sorted([d for d in dates_col.dropna().unique()])
        if not dates:
            self.unique_dates = []
            self.scale_min.configure(from_=0, to=0)
            self.scale_max.configure(from_=0, to=0)
            self.date_label.config(text="YYYY-MM-DD → YYYY-MM-DD")
            return
        self.unique_dates = [d if isinstance(d, date) else pd.to_datetime(d).date() for d in dates]
        n = len(self.unique_dates) - 1
        self.scale_min.configure(from_=0, to=n)
        self.scale_max.configure(from_=0, to=n)
        self.scale_min.set(0)
        self.scale_max.set(n)
        self.date_min_idx.set(0)
        self.date_max_idx.set(n)
        self._update_date_label()

    def _on_site_select(self):
        self.selected_sites = [self.site_listbox.get(i) for i in self.site_listbox.curselection()]
        self.update_plots()

    def _on_species_select(self):
        self.selected_species = [self.species_listbox.get(i) for i in self.species_listbox.curselection()]
        self.update_plots()

    def _on_slider_change(self, which):
        try:
            min_idx = int(round(self.scale_min.get()))
            max_idx = int(round(self.scale_max.get()))
        except Exception: return
        if min_idx > max_idx:
            if which=='min': min_idx=max_idx; self.scale_min.set(min_idx)
            else: max_idx=min_idx; self.scale_max.set(max_idx)
        self.date_min_idx.set(min_idx)
        self.date_max_idx.set(max_idx)
        self._update_date_label()
        self.update_plots()

    def _update_date_label(self):
        if not self.unique_dates:
            self.date_label.config(text="YYYY-MM-DD → YYYY-MM-DD")
            return
        dmin = self.unique_dates[self.date_min_idx.get()]
        dmax = self.unique_dates[self.date_max_idx.get()]
        self.date_label.config(text=f"{human_date(dmin)} → {human_date(dmax)}")

    # ---------------------------
    # Plot Helpers
    # ---------------------------
    def _filter_df(self):
        df = self.df.copy()
        if self.unique_dates:
            dmin = self.unique_dates[self.date_min_idx.get()]
            dmax = self.unique_dates[self.date_max_idx.get()]
            df = df[(df['recorded_date']>=dmin) & (df['recorded_date']<=dmax)]
        if self.selected_sites: df = df[df['site'].isin(self.selected_sites)]
        if self.selected_species: df = df[df['species'].isin(self.selected_species)]
        return self._add_bins(df)

    def update_plots(self):
        df = self._filter_df()
        for fig in self.figures: fig.clf()
        draw_funcs = [
            self._draw_pie,
            self._draw_accumulation_curve,
            self._draw_time_series,
            self._draw_heatmap_days_freq,
            self._draw_rose,
            self._draw_rayleigh
        ]
        for i, func in enumerate(draw_funcs):
            ax = self.figures[i].add_subplot(111, projection='polar' if i >= 4 else None)
            if i == 0:
                func(ax, df, expanded=False)
            else:
                func(ax, df)
            self.canvases[i].draw()

    def _draw_pie(self, ax, df, expanded=False):
        ax.clear()
        if "species" not in df.columns or df.empty:
            ax.text(0.5, 0.5, 'No hay datos', ha='center', va='center')
            return
        counts = df['species'].value_counts()
        if counts.empty:
            ax.text(0.5, 0.5, 'No hay datos', ha='center', va='center')
            return

        fs = self.fontsize.get()
        total = int(counts.sum())
        pcts = 100.0 * counts.values / counts.sum()
        color_map = self._species_color_map()
        pie_colors = [color_map.get(sp, (0.5, 0.5, 0.5)) for sp in counts.index]

        wedges, _ = ax.pie(
            counts.values,
            labels=None,
            colors=pie_colors,
            startangle=90,
            wedgeprops=dict(width=0.55, edgecolor='white', linewidth=1.5)
        )

        ax.set_aspect('equal')
        xlim = (-2.2, 2.2)
        ylim = (-1.5, 1.5)
        ax.set_xlim(*xlim)
        ax.set_ylim(*ylim)

        # Escala puntos por unidad de datos (para calcular separación mínima entre etiquetas)
        fig = ax.figure
        pos = ax.get_position()
        w_pts = fig.get_size_inches()[0] * 72 * pos.width
        h_pts = fig.get_size_inches()[1] * 72 * pos.height
        pts_per_unit = min(w_pts / (xlim[1] - xlim[0]), h_pts / (ylim[1] - ylim[0]))
        pts_per_unit = max(pts_per_unit, 1.0)

        label_fs = max(7, fs - 1)
        n_lines = 2 if expanded else 1
        gap = (label_fs * 1.5 * n_lines) / pts_per_unit

        items = []
        for wedge, sp, cnt, pct in zip(wedges, counts.index.tolist(), counts.values, pcts):
            ang = (wedge.theta2 - wedge.theta1) / 2. + wedge.theta1
            x = np.cos(np.deg2rad(ang))
            y = np.sin(np.deg2rad(ang))
            if expanded:
                text = f"{sp}\n{int(cnt)} ({pct:.1f}%)"
            else:
                text = f"{sp} ({int(cnt)})"
            items.append({
                'text': text, 'ang': ang, 'x': x, 'y': y,
                'side': 1 if x >= 0 else -1,
                'ty': 1.3 * y
            })

        # Anti-superposición por lado (derecha / izquierda)
        y_lo, y_hi = ylim[0] + 0.1, ylim[1] - 0.1
        for side in (1, -1):
            group = [it for it in items if it['side'] == side]
            group.sort(key=lambda it: it['ty'], reverse=True)
            if not group:
                continue
            group[0]['ty'] = min(group[0]['ty'], y_hi)
            for i in range(1, len(group)):
                group[i]['ty'] = min(group[i]['ty'], group[i - 1]['ty'] - gap)
            group[-1]['ty'] = max(group[-1]['ty'], y_lo)
            for i in range(len(group) - 2, -1, -1):
                group[i]['ty'] = max(group[i]['ty'], group[i + 1]['ty'] + gap)

        for it in items:
            side = it['side']
            ax.annotate(
                it['text'],
                xy=(it['x'], it['y']),
                xytext=(1.4 * side, it['ty']),
                ha='left' if side > 0 else 'right',
                va='center',
                fontsize=label_fs,
                arrowprops=dict(
                    arrowstyle='-',
                    color='gray',
                    lw=0.8,
                    connectionstyle=f"angle,angleA=0,angleB={it['ang']}"
                )
            )

        # Conteo dentro del anillo solo en porciones grandes
        for wedge, cnt, pct in zip(wedges, counts.values, pcts):
            if pct < 8:
                continue
            ang = (wedge.theta2 - wedge.theta1) / 2. + wedge.theta1
            ax.annotate(
                f'{int(cnt)}',
                xy=(np.cos(np.deg2rad(ang)) * 0.72, np.sin(np.deg2rad(ang)) * 0.72),
                ha='center', va='center',
                fontsize=max(7, fs - 1),
                fontweight='bold',
                color='white'
            )

        centre_circle = plt.Circle((0, 0), 0.45, fc='white', ec='white')
        ax.add_artist(centre_circle)
        ax.text(0, 0, f'N={total}', ha='center', va='center',
                fontsize=fs + 1, color='#333333')

        ax.set_title('Especies', fontsize=fs + 2)

    def _draw_accumulation_curve(self, ax, df):
        ax.clear()
        if df.empty or 'recorded_date' not in df.columns:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center'); return
        df_sorted = df.sort_values('recorded_date')
        cumulative_species = []
        seen_species = set()
        dates = []
        for date_val, group in df_sorted.groupby('recorded_date'):
            seen_species.update(group['species'].dropna())
            cumulative_species.append(len(seen_species))
            dates.append(date_val)
        if not dates:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center'); return
        x = [datetime(d.year, d.month, d.day) for d in dates]
        ax.plot(x, cumulative_species, marker='o', linewidth=self.linewidth.get())
        ax.set_xlabel('Fecha', fontsize=self.fontsize.get())
        ax.set_ylabel('Especies acumuladas', fontsize=self.fontsize.get())
        ax.set_title('Curva de acumulación', fontsize=self.fontsize.get()+2)
        ax.tick_params(axis='x', rotation=30)
        ax.grid(True, linestyle='--', alpha=0.5)
        ax.relim()
        ax.autoscale_view()

    def _draw_time_series(self, ax, df):
        ax.clear()
        if "species" not in df.columns or df.empty or 'bin_start' not in df.columns:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center'); return

        species_list = self.selected_species if self.selected_species else df['species'].dropna().unique()
        color_map = self._species_color_map()

        all_bins = pd.DatetimeIndex(df['bin_start'].dropna().unique()).sort_values()
        if len(all_bins) == 0:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center'); return

        bin_h = max(1, int(self.bin_hours.get()))
        y_max_seen = 0

        for sp in species_list:
            sub = df[df['species']==sp]
            ts = sub.groupby('bin_start').size()
            ts = ts.reindex(all_bins, fill_value=0)

            if ts.empty:
                continue

            x = list(ts.index.to_pydatetime())
            y = ts.values.astype(int)

            if len(y) > 0 and int(y.max()) > y_max_seen:
                y_max_seen = int(y.max())

            ax.scatter(x, y, label=str(sp), s=50, alpha=0.7,
                       facecolors=[color_map.get(sp, (0.5, 0.5, 0.5))],
                       edgecolors='black', linewidth=0.5)

        ax.set_xlabel('Fecha', fontsize=self.fontsize.get())
        ax.set_ylabel('Eventos', fontsize=self.fontsize.get())
        ax.tick_params(axis='x', rotation=30)

        if 'recorded_date' in df.columns:
            valid_dates = df['recorded_date'].dropna()
            if len(valid_dates) > 0:
                delta = (valid_dates.max() - valid_dates.min()).days
                if bin_h < 24:
                    locator = mdates.AutoDateLocator()
                    ax.xaxis.set_major_locator(locator)
                    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
                elif delta <= 31:
                    ax.xaxis.set_major_locator(mdates.DayLocator())
                    ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d'))
                elif delta <= 90:
                    ax.xaxis.set_major_locator(mdates.WeekdayLocator())
                    ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d'))
                else:
                    ax.xaxis.set_major_locator(mdates.MonthLocator())
                    ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))

        ax.relim()
        ax.autoscale_view()
        if y_max_seen > 0:
            ax.set_ylim(bottom=0, top=y_max_seen * 1.15 + 1)
        else:
            ax.set_ylim(bottom=0)

        if len(species_list) > 0:
            ax.legend(fontsize=max(7, self.fontsize.get()-2), loc='best')
        ax.grid(True, which='major', axis='both', linestyle='--', linewidth=0.5, alpha=0.6)
        ax.set_title(f'Eventos (bin {bin_h} h)', fontsize=self.fontsize.get()+2)

    def _draw_heatmap_days_freq(self, ax, df):
        ax.clear()
        if df.empty or 'bin_start' not in df.columns or df['bin_start'].dropna().empty:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center'); return
        bin_h = max(1, int(self.bin_hours.get()))
        bin_counts = df.groupby('bin_start').size()
        dates = bin_counts.index
        data = bin_counts.values.reshape(1, -1)
        fmt = '%m-%d' if bin_h >= 24 else '%m-%d %Hh'
        labels = [d.strftime(fmt) for d in dates]
        im = ax.imshow(data, aspect='auto', cmap='YlOrRd', interpolation='nearest')
        ax.set_yticks([])
        ax.set_xlabel('Bins' if bin_h != 24 else 'Días', fontsize=self.fontsize.get())
        ax.set_title('Frecuencia de eventos', fontsize=self.fontsize.get()+2)
        cbar = ax.figure.colorbar(im, ax=ax, orientation='horizontal', pad=0.2)
        cbar.set_label('Eventos', fontsize=self.fontsize.get()-1)
        if len(labels) > 10:
            step = max(1, len(labels)//10)
            ax.set_xticks(np.arange(len(labels))[::step])
            ax.set_xticklabels(labels[::step], rotation=45, ha='right', fontsize=self.fontsize.get()-2)
        else:
            ax.set_xticks(np.arange(len(labels)))
            ax.set_xticklabels(labels, rotation=45, ha='right', fontsize=self.fontsize.get()-2)

    def _apply_hour_labels(self, ax):
        tick_hours = np.array([0, 3, 6, 9, 12, 15, 18, 21])
        tick_angles_deg = tick_hours * 15.0
        tick_labels = [f"{int(h)}h" for h in tick_hours]
        ax.set_thetagrids(tick_angles_deg, labels=tick_labels, fontsize=self.fontsize.get()-1)
        ax.set_rlabel_position(0)

    def _draw_rose(self, ax, df):
        ax.clear()
        if "species" not in df.columns or df.empty:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center', transform=ax.transAxes); return
        hours = df['recorded_hour'].dropna().astype(int)
        if hours.empty:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center', transform=ax.transAxes); return
        bins = np.arange(0, 25)
        counts, _ = np.histogram(hours, bins=bins)
        angles = hours_to_radians(bins[:-1])
        width = 2 * math.pi / 24
        ax.bar(angles, counts, width=width, align='edge', alpha=0.8)
        ax.set_theta_zero_location('N')
        ax.set_theta_direction(-1)
        self._apply_hour_labels(ax)

        # Anillos radiales solo con valores enteros
        max_c = max(1, int(counts.max()))
        step = max(1, math.ceil(max_c / 5))
        top = int(math.ceil(max_c / step) * step)
        ticks = np.arange(step, top + 1, step)
        ax.set_ylim(0, top)
        ax.set_rticks(ticks)
        ax.set_yticklabels([str(int(t)) for t in ticks], fontsize=max(7, self.fontsize.get() - 2))

        ax.set_title('Actividad horaria', fontsize=self.fontsize.get()+2, pad=18)

    def _draw_rayleigh(self, ax, df, alpha=0.05):
        ax.clear()
        if "species" not in df.columns or df.empty:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center', transform=ax.transAxes); return
        sub = df.loc[df['recorded_hour'].notna(), ['recorded_hour', 'species']].copy()
        if sub.empty:
            ax.text(0.5,0.5,'No hay datos', ha='center', va='center', transform=ax.transAxes); return
        sub['h'] = sub['recorded_hour'].astype(int)

        thetas = hours_to_radians(sub['h'].values)
        n = len(thetas)
        x = np.cos(thetas).mean()
        y = np.sin(thetas).mean()
        r = math.hypot(x, y)
        theta_mean = math.atan2(y, x) % (2 * math.pi)

        # Test de Rayleigh (Zar): p-valor con corrección para n pequeño
        R = n * r
        p_val = math.exp(math.sqrt(1 + 4 * n + 4 * (n ** 2 - R ** 2)) - (1 + 2 * n))
        p_val = min(1.0, max(0.0, p_val))

        # Radio crítico para alfa (resuelve p(R) = alfa con la misma fórmula)
        base = (1 + 2 * n) + math.log(alpha)
        if base > 0:
            r_crit = 0.5 * math.sqrt(max(0.0, (1 + 2 * n) ** 2 - base ** 2)) / n
        else:
            r_crit = 1.0
        significant = p_val < alpha
        arrow_color = 'red' if significant else 'gray'

        # Apilado radial: observaciones de la misma hora se apilan hacia afuera
        r0 = 1.08
        step = 0.08
        sub = sub.sort_values(['h', 'species']).reset_index(drop=True)
        sub['k'] = sub.groupby('h').cumcount()
        max_stack = int(sub['k'].max()) + 1
        r_top = max(1.2, r0 + (max_stack - 1) * step + 0.08)

        color_map = self._species_color_map()
        pt_colors = [color_map.get(sp, (0.5, 0.5, 0.5)) for sp in sub['species']]
        pt_thetas = hours_to_radians(sub['h'].values)
        pt_radii = r0 + sub['k'].values * step

        ax.set_theta_zero_location('N')
        ax.set_theta_direction(-1)
        ax.set_ylim(0, r_top)
        ax.spines['polar'].set_visible(False)

        # Grilla: círculos internos hasta r=1 (sin labels) y radios cada 3 h solo hasta r=1
        ax.set_rticks([0.25, 0.5, 0.75, 1.0])
        ax.set_yticklabels([])
        ax.xaxis.grid(False)
        ax.set_xticklabels([])
        tick_hours = np.array([0, 3, 6, 9, 12, 15, 18, 21])
        tick_angles = np.deg2rad(tick_hours * 15.0)
        for a in tick_angles:
            ax.plot([a, a], [0, 1.0], color='lightgray', linewidth=0.6, zorder=1)

        # Círculo unitario (referencia para los puntos)
        circ_theta = np.linspace(0, 2 * np.pi, 360)
        ax.plot(circ_theta, np.ones_like(circ_theta), color='black', linewidth=1.0, zorder=2)

        # Horarios por dentro del círculo
        for h, a in zip(tick_hours, tick_angles):
            ax.text(a, 0.86, f"{int(h)}h", ha='center', va='center',
                    fontsize=max(7, self.fontsize.get() - 1), color='#444444', zorder=2)

        # Observaciones por fuera del círculo, apiladas y coloreadas por especie
        ax.scatter(pt_thetas, pt_radii, c=pt_colors, s=16, alpha=0.85,
                   edgecolors='none', clip_on=False, zorder=4)

        # Círculo de significancia
        ax.plot(circ_theta, np.full_like(circ_theta, min(r_crit, 1.0)), linestyle='--',
                linewidth=1.2, color='black', alpha=0.8, zorder=3,
                label=f'α={alpha} (r crit={r_crit:.2f})')

        ax.arrow(theta_mean, 0, 0, r, width=0.04, head_width=0.08,
                 length_includes_head=True, color=arrow_color, zorder=5)

        # Fase media en el centro, solo si es significativa
        if significant:
            mean_hour = radians_to_hours(theta_mean)
            ax.text(0, 0, f"{mean_hour:.1f}h",
                    ha='center', va='center', fontsize=self.fontsize.get(),
                    color=arrow_color, fontweight='bold', zorder=6,
                    bbox=dict(boxstyle='round,pad=0.2', fc='white', ec=arrow_color, alpha=0.9))

        ax.legend(loc='lower right', bbox_to_anchor=(1.25, -0.12),
                  fontsize=max(7, self.fontsize.get() - 3), frameon=False)
        estado = 'sig.' if significant else 'n.s.'
        ax.set_title(f'Rayleigh (r={r:.2f}, p={p_val:.3f}, {estado})',
                     fontsize=self.fontsize.get()+2, pad=18)

    # ---------------------------
    # Click & Export Handlers
    # ---------------------------
    def _on_plot_click(self, event, idx):
        self._open_large_plot(idx)

    def _open_large_plot(self, idx):
        df = self._filter_df()
        top = tk.Toplevel(self)
        top.title(f"Gráfico {idx}")
        top.geometry("900x650")
        fig = Figure(figsize=(8,6), dpi=100)
        canvas = FigureCanvasTkAgg(fig, master=top)
        canvas.get_tk_widget().pack(fill='both', expand=True)

        draw_map = {
            0: (self._draw_pie, None, 'Especies'),
            1: (self._draw_accumulation_curve, None, 'Acumulacion'),
            2: (self._draw_time_series, None, 'Eventos_por_bin'),
            3: (self._draw_heatmap_days_freq, None, 'Heatmap_Frecuencias'),
            4: (self._draw_rose, 'polar', 'Actividad_horaria'),
            5: (self._draw_rayleigh, 'polar', 'Rayleigh')
        }
        func, proj, sheet = draw_map[idx]
        ax = fig.add_subplot(111, projection=proj) if proj else fig.add_subplot(111)

        if idx == 0:
            func(ax, df, expanded=True)
        else:
            func(ax, df)

        title_filters = []
        if self.selected_sites:
            title_filters.append("Sitio: " + ",".join(self.selected_sites))
        if self.unique_dates:
            dmin = self.unique_dates[self.date_min_idx.get()]
            dmax = self.unique_dates[self.date_max_idx.get()]
            title_filters.append(f"Fechas: {human_date(dmin)} → {human_date(dmax)}")
        if title_filters:
            fig.suptitle(" - ".join(title_filters), fontsize=self.fontsize.get()+4)

        btn_frame = ttk.Frame(top)
        btn_frame.pack(fill='x')
        ttk.Button(btn_frame, text="Guardar PNG", command=lambda:self._save_fig(fig)).pack(side='left', padx=6, pady=6)
        ttk.Button(btn_frame, text="Exportar tabla (.xlsx)", command=lambda:self._export_table_for_plot(df, sheet)).pack(side='left', padx=6)
        ttk.Button(btn_frame, text="Cerrar", command=top.destroy).pack(side='right', padx=6)
        canvas.draw()

    def _save_fig(self, fig):
        path = filedialog.asksaveasfilename(initialdir=self.output_folder, defaultextension='.png', filetypes=[('PNG','*.png')])
        if not path: return
        fig.savefig(path, bbox_inches='tight')
        messagebox.showinfo('Guardado', f'Imagen guardada en:\n{path}')

    def _export_table_for_plot(self, df, sheet_name):
        if sheet_name == 'Especies':
            table = df[['session_id','site','camera','recorded_at_dt','species','n_videos']].copy()
        elif sheet_name == 'Acumulacion':
            table = df.sort_values('recorded_date').groupby('recorded_date')['species'] \
                      .apply(lambda x: len(x.dropna().unique())).reset_index(name='nuevas_especies')
        elif sheet_name == 'Eventos_por_bin':
            table = df.groupby('bin_start').size().reset_index(name='eventos')
        elif sheet_name == 'Heatmap_Frecuencias':
            table = df.groupby('bin_start').size().reset_index(name='intensidad')
        else:
            table = df[['session_id','site','camera','recorded_at_dt','recorded_hour']].copy()

        if 'recorded_at_dt' in table.columns:
            table['recorded_at_dt'] = table['recorded_at_dt'].dt.strftime('%Y-%m-%d %H:%M:%S')
        if 'recorded_date' in table.columns:
            table['recorded_date'] = table['recorded_date'].apply(lambda x: x.strftime('%Y-%m-%d'))
        if 'bin_start' in table.columns:
            table['bin_start'] = table['bin_start'].dt.strftime('%Y-%m-%d %H:%M:%S')

        default = os.path.join(self.output_folder, f"{sheet_name}.xlsx")
        path = filedialog.asksaveasfilename(initialdir=self.output_folder, defaultextension='.xlsx',
                                            initialfile=os.path.basename(default), filetypes=[('Excel','*.xlsx')])
        if not path: return
        try:
            table.to_excel(path, index=False)
            messagebox.showinfo('Exportado', f'Tabla exportada a:\n{path}')
        except Exception as e:
            messagebox.showerror('Error', f'No se pudo exportar:\n{e}')

    def export_all_tables(self):
        df = self._filter_df()
        default = os.path.join(self.output_folder, 'analisis_completo.xlsx')
        path = filedialog.asksaveasfilename(initialdir=self.output_folder, defaultextension='.xlsx',
                                            initialfile=os.path.basename(default), filetypes=[('Excel','*.xlsx')])
        if not path: return
        try:
            with pd.ExcelWriter(path, engine='openpyxl') as writer:
                t0 = df[['session_id','site','camera','recorded_at_dt','species','n_videos']].copy()
                t0['recorded_at_dt'] = t0['recorded_at_dt'].dt.strftime('%Y-%m-%d %H:%M:%S')
                t0.to_excel(writer, sheet_name='Especies', index=False)

                t1 = df.sort_values('recorded_date').groupby('recorded_date')['species'] \
                       .apply(lambda x: len(x.dropna().unique())).reset_index(name='nuevas_especies')
                t1['recorded_date'] = t1['recorded_date'].apply(lambda x: x.strftime('%Y-%m-%d'))
                t1.to_excel(writer, sheet_name='Acumulacion', index=False)

                t2 = df.groupby('bin_start').size().reset_index(name='eventos')
                t2['bin_start'] = t2['bin_start'].dt.strftime('%Y-%m-%d %H:%M:%S')
                t2.to_excel(writer, sheet_name='Eventos_por_bin', index=False)

                t3 = df.groupby('bin_start').size().reset_index(name='intensidad')
                t3['bin_start'] = t3['bin_start'].dt.strftime('%Y-%m-%d %H:%M:%S')
                t3.to_excel(writer, sheet_name='Heatmap_Frecuencias', index=False)

                t4 = df[['session_id','site','camera','recorded_at_dt','recorded_hour']].copy()
                t4['recorded_at_dt'] = t4['recorded_at_dt'].dt.strftime('%Y-%m-%d %H:%M:%S')
                t4.to_excel(writer, sheet_name='Actividad_horaria', index=False)

                t5 = df[['session_id','site','camera','recorded_at_dt','recorded_hour']].copy()
                t5['recorded_at_dt'] = t5['recorded_at_dt'].dt.strftime('%Y-%m-%d %H:%M:%S')
                t5.to_excel(writer, sheet_name='Rayleigh', index=False)

            messagebox.showinfo('Exportado', f'Archivo Excel creado:\n{path}')
        except Exception as e:
            messagebox.showerror('Error', f'No se pudo exportar:\n{e}')

    def export_all_pngs(self):
        base = os.path.join(self.output_folder, 'plot')
        df = self._filter_df()
        names = ['Especies','Acumulacion','Eventos_por_bin','Heatmap_Frecuencias','Actividad_horaria','Rayleigh']
        for i in range(6):
            fig = Figure(figsize=(8,6), dpi=100)
            proj = 'polar' if i >= 4 else None
            ax = fig.add_subplot(111, projection=proj) if proj else fig.add_subplot(111)
            if i == 0: self._draw_pie(ax, df, expanded=False)
            elif i == 1: self._draw_accumulation_curve(ax, df)
            elif i == 2: self._draw_time_series(ax, df)
            elif i == 3: self._draw_heatmap_days_freq(ax, df)
            elif i == 4: self._draw_rose(ax, df)
            else: self._draw_rayleigh(ax, df)
            path = f"{base}_{names[i]}.png"
            try:
                fig.savefig(path, bbox_inches='tight')
            except Exception:
                pass
        messagebox.showinfo('Exportado', f'PNG generados en carpeta:\n{self.output_folder}')

    def _back_to_main(self):
        try:
            from main import MainApp
            self.destroy()
            MainApp().mainloop()
        except Exception:
            self.destroy()

if __name__ == '__main__':
    app = AnalysisGUI()
    app.mainloop()