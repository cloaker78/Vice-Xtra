import {useCallback, useEffect, useState} from 'react';

import {api} from '../lib/api';
import {t} from '../lib/i18n';
import type {AudioLayer, AudioTrayState} from '../lib/types';
import {useStore} from '../state/store';

const PRESET_ORDER = ['medal_standard', 'stream_safe', 'full_layered', 'game_only'] as const;

export function AudioTray({compact = false}: {compact?: boolean}) {
  const {saveConfig, notify} = useStore();
  const [tray, setTray] = useState<AudioTrayState | null>(null);
  const [levels, setLevels] = useState<Record<string, {db: number; level: number}>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const loadTray = useCallback(async () => {
    try {
      const data = await api.audioTray();
      setTray(data);
    } catch (err) {
      console.debug('Loading audio tray failed', err);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadTray();
    const id = window.setInterval(() => void loadTray(), 5000);
    return () => window.clearInterval(id);
  }, [loadTray]);

  // Poll live VU meter levels while the Audio Tray is visible.
  useEffect(() => {
    let alive = true;
    let inFlight = false;
    const tick = async () => {
      if (!alive || inFlight) return;
      inFlight = true;
      try {
        const res = await api.audioLevels();
        if (alive) setLevels(res.levels ?? {});
      } catch {
        // PipeWire may be absent in headless/test runs.
      } finally {
        inFlight = false;
      }
    };
    void tick();
    const id = window.setInterval(() => void tick(), 550);
    return () => {
      alive = false;
      window.clearInterval(id);
    };
  }, []);

  const patchRecording = useCallback(
    async (tag: string, patch: Record<string, unknown>, okToast?: string) => {
      setBusy(tag);
      try {
        await saveConfig({recording: patch});
        await loadTray();
        if (okToast) {
          notify({kind: 'info', title: okToast, tone: 'accent', holdMs: 2800});
        }
      } catch (err) {
        notify({
          kind: 'error',
          title: t('audioTray.errApply'),
          detail: (err as Error).message,
          tone: 'error',
          holdMs: 6000,
        });
      } finally {
        setBusy(null);
      }
    },
    [saveConfig, loadTray, notify],
  );

  const applyPreset = async (presetId: string) => {
    setBusy(`preset:${presetId}`);
    try {
      const res = await api.applyAudioPreset(presetId);
      if (!res.ok) throw new Error(res.error || t('audioTray.errApply'));
      await loadTray();
      notify({
        kind: 'info',
        title: t('audioTray.presetApplied'),
        detail: tray?.presets?.[presetId]?.name ?? presetId,
        tone: 'accent',
        holdMs: 3000,
      });
    } catch (err) {
      notify({
        kind: 'error',
        title: t('audioTray.errApply'),
        detail: (err as Error).message,
        tone: 'error',
        holdMs: 6000,
      });
    } finally {
      setBusy(null);
    }
  };

  const toggleMicMute = async () => {
    setBusy('mic-mute');
    try {
      const res = await api.toggleMicMute();
      setTray(prev => (prev ? {...prev, mic_muted: res.mic_muted} : prev));
    } catch (err) {
      notify({kind: 'error', title: t('audioTray.errApply'), detail: (err as Error).message, tone: 'error', holdMs: 5000});
    } finally {
      setBusy(null);
    }
  };

  const routeNow = async () => {
    setBusy('route');
    try {
      const res = await api.routeAudioApps();
      await loadTray();
      notify({
        kind: 'info',
        title: t('audioTray.routedToast', {count: res.routed ?? 0}),
        tone: 'accent',
        holdMs: 2500,
      });
    } catch (err) {
      notify({kind: 'error', title: t('audioTray.errApply'), detail: (err as Error).message, tone: 'error', holdMs: 5000});
    } finally {
      setBusy(null);
    }
  };

  if (loading && !tray) {
    return <div className="atray-loading">{t('audioTray.loading')}</div>;
  }
  if (!tray) {
    return <div className="atray-loading">{t('audioTray.unavailable')}</div>;
  }

  const updateLayer = (layerId: string, updater: (layer: AudioLayer) => AudioLayer) => {
    const next = tray.layers.map(l => (l.id === layerId ? updater(l) : l));
    setTray({...tray, layers: next});
    void patchRecording(`layer:${layerId}`, {audio_layers: next});
  };

  const assignAppToLayer = (appKey: string, targetLayerId: string) => {
    const norm = appKey.trim().toLowerCase();
    if (!norm) return;
    const next = tray.layers.map(l => {
      const filtered = (l.apps ?? []).filter(a => a.toLowerCase() !== norm);
      if (l.id === targetLayerId) {
        return {...l, enabled: true, apps: [...filtered, norm]};
      }
      return {...l, apps: filtered};
    });
    setTray({...tray, layers: next});
    void patchRecording(`app:${norm}`, {audio_layers: next}, t('audioTray.appMoved', {app: appKey, layer: targetLayerId}));
  };

  const apps = tray.pipewire?.apps ?? [];
  const enabledCount = tray.layers.filter(l => l.enabled).length;

  return (
    <div className={`atray ${compact ? 'atray-compact' : ''}`}>
      {/* Master Header & Status */}
      <div className="atray-hero">
        <div className="atray-hero-main">
          <div className="atray-title-row">
            <h2>{t('audioTray.title')}</h2>
            <span className={`atray-pill ${tray.enabled ? 'atray-pill-on' : ''}`}>
              {tray.enabled
                ? tray.router_active
                  ? t('audioTray.pipewireIsolated', {count: enabledCount})
                  : t('audioTray.layeredActive', {count: enabledCount})
                : t('audioTray.singleTrackMode')}
            </span>
          </div>
          <p className="atray-sub">{t('audioTray.subtitle')}</p>
        </div>

        <div className="atray-hero-actions">
          <button
            type="button"
            className={`btn ${tray.enabled ? '' : 'btn-quiet'}`}
            disabled={busy !== null}
            onClick={() =>
              void patchRecording(
                'enable',
                {
                  audio_layering_enabled: !tray.enabled,
                  audio_layers: tray.layers,
                },
                !tray.enabled ? t('audioTray.enabledToast') : t('audioTray.disabledToast'),
              )
            }>
            {tray.enabled ? t('audioTray.disableLayering') : t('audioTray.enableLayering')}
          </button>

          <button
            type="button"
            className={`btn ${tray.mic_muted ? 'btn-danger-solid' : 'btn-quiet'}`}
            disabled={busy === 'mic-mute'}
            onClick={() => void toggleMicMute()}>
            {tray.mic_muted ? t('audioTray.micMutedBtn') : t('audioTray.micLiveBtn')}
          </button>
        </div>
      </div>

      {/* Presets Strip */}
      <div className="atray-presets">
        <span className="atray-label">{t('audioTray.presets')}</span>
        <div className="atray-preset-row">
          {PRESET_ORDER.map(pid => {
            const p = tray.presets?.[pid];
            if (!p) return null;
            return (
              <button
                key={pid}
                type="button"
                className="atray-preset-btn"
                disabled={busy !== null}
                title={p.description}
                onClick={() => void applyPreset(pid)}>
                <b>{p.name}</b>
                <span>{p.description}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Global Layering Switches */}
      <div className="atray-controls-bar">
        <label className="atray-check">
          <input
            type="checkbox"
            checked={tray.exclude_clip_sounds}
            disabled={busy !== null}
            onChange={e =>
              void patchRecording('exclude_sfx', {exclude_clip_sounds: e.target.checked})
            }
          />
          <span>{t('audioTray.excludeClipSounds')}</span>
        </label>

        <label className="atray-check">
          <input
            type="checkbox"
            checked={tray.mix_first}
            disabled={busy !== null}
            onChange={e =>
              void patchRecording('mix_first', {audio_tracks_mix_first: e.target.checked})
            }
          />
          <span>{t('audioTray.mixFirstTrack')}</span>
        </label>

        <label className="atray-select-wrap">
          <span>{t('audioTray.routingMode')}</span>
          <select
            value={tray.mode}
            disabled={busy !== null}
            onChange={e => void patchRecording('mode', {audio_layering_mode: e.target.value})}>
            <option value="auto">{t('audioTray.modeAuto')}</option>
            <option value="pipewire">{t('audioTray.modePipewire')}</option>
            <option value="gsr_native">{t('audioTray.modeGsr')}</option>
          </select>
        </label>

        {tray.router_active ? (
          <button
            type="button"
            className="btn btn-quiet btn-sm"
            disabled={busy !== null}
            onClick={() => void routeNow()}>
            {t('audioTray.routeAppsNow')}
          </button>
        ) : null}
      </div>

      {/* Multi-Track Layer Cards */}
      <div className="atray-grid">
        {tray.layers.map(layer => {
          const meter = levels[layer.id]?.level ?? 0;
          const db = levels[layer.id]?.db ?? -60;
          const volPct = Math.round((layer.volume ?? 1) * 100);
          const layerApps = apps.filter(a => a.category === layer.id);
          const sinkName = tray.active_virtual_sinks?.[layer.id];
          const isMic = layer.id === 'mic';

          return (
            <div
              key={layer.id}
              className={`atray-card ${layer.enabled ? '' : 'atray-card-off'}`}
              style={{['--layer-color' as string]: layer.color || '#3b82f6'}}>
              <div className="atray-card-head">
                <div className="atray-card-title">
                  <span className="atray-dot" />
                  <b>{layer.name}</b>
                  {sinkName ? <span className="atray-tag mono">{sinkName}</span> : null}
                </div>
                <label className="atray-switch">
                  <input
                    type="checkbox"
                    checked={layer.enabled}
                    disabled={busy !== null}
                    onChange={e =>
                      updateLayer(layer.id, l => ({...l, enabled: e.target.checked}))
                    }
                  />
                  <span>{layer.enabled ? t('audioTray.on') : t('audioTray.off')}</span>
                </label>
              </div>

              {/* Live VU Meter */}
              <div className="atray-meter-wrap" title={`${db.toFixed(1)} dB`}>
                <div className="atray-meter-track">
                  <div
                    className="atray-meter-fill"
                    style={{width: `${Math.round(meter * 100)}%`}}
                  />
                </div>
                <span className="atray-meter-db mono">
                  {db <= -59 ? '-∞' : `${db.toFixed(0)} dB`}
                </span>
              </div>

              {/* Volume Fader (0-200%) */}
              <div className="atray-fader">
                <span className="atray-fader-label">{t('audioTray.volume')}</span>
                <input
                  type="range"
                  min={0}
                  max={200}
                  step={5}
                  value={volPct}
                  disabled={!layer.enabled}
                  onChange={e => {
                    const v = Number(e.target.value) / 100;
                    setTray(prev =>
                      prev
                        ? {
                            ...prev,
                            layers: prev.layers.map(l =>
                              l.id === layer.id ? {...l, volume: v} : l,
                            ),
                          }
                        : prev,
                    );
                  }}
                  onMouseUp={e => {
                    const v = Number((e.target as HTMLInputElement).value) / 100;
                    updateLayer(layer.id, l => ({...l, volume: v}));
                  }}
                  onKeyUp={e => {
                    const v = Number((e.target as HTMLInputElement).value) / 100;
                    updateLayer(layer.id, l => ({...l, volume: v}));
                  }}
                />
                <span className="atray-fader-val mono">{volPct}%</span>
              </div>

              {/* Track 0 Mix inclusion & Mic mute */}
              <div className="atray-card-foot">
                <label className="atray-check atray-check-sm">
                  <input
                    type="checkbox"
                    checked={layer.include_in_mix}
                    disabled={!layer.enabled || busy !== null}
                    onChange={e =>
                      updateLayer(layer.id, l => ({...l, include_in_mix: e.target.checked}))
                    }
                  />
                  <span>{t('audioTray.includeInMix')}</span>
                </label>

                {isMic ? (
                  <button
                    type="button"
                    className={`btn btn-sm ${tray.mic_muted ? 'btn-danger-solid' : 'btn-quiet'}`}
                    onClick={() => void toggleMicMute()}>
                    {tray.mic_muted ? t('audioTray.unmuteMic') : t('audioTray.muteMic')}
                  </button>
                ) : null}
              </div>

              {/* Live PipeWire Apps Routed Here */}
              {!isMic ? (
                <div className="atray-apps">
                  {layerApps.length === 0 ? (
                    <span className="atray-apps-empty">
                      {layer.id === 'sfx'
                        ? t('audioTray.sfxHint')
                        : t('audioTray.noLiveApps')}
                    </span>
                  ) : (
                    layerApps.map(app => (
                      <div key={`${app.index}-${app.name}`} className="atray-app-chip">
                        <span className="atray-app-name" title={app.binary || app.name}>
                          {app.name}
                        </span>
                        <select
                          aria-label={t('audioTray.moveApp', {app: app.name})}
                          value={layer.id}
                          onChange={e =>
                            assignAppToLayer(app.binary || app.name, e.target.value)
                          }>
                          {tray.layers
                            .filter(opt => opt.id !== 'mic')
                            .map(opt => (
                              <option key={opt.id} value={opt.id}>
                                {opt.name}
                              </option>
                            ))}
                        </select>
                      </div>
                    ))
                  )}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>

      {/* Microphone Studio Processing Bar */}
      <div className="atray-mic-studio">
        <div className="atray-mic-studio-head">
          <h3>{t('audioTray.micStudio')}</h3>
          <span className="atray-sub">{t('audioTray.micStudioHint')}</span>
        </div>
        <div className="atray-mic-studio-grid">
          <label className="atray-check">
            <input
              type="checkbox"
              checked={tray.mic_noise_gate}
              onChange={e =>
                void patchRecording('mic_gate', {mic_noise_gate: e.target.checked})
              }
            />
            <span>{t('audioTray.noiseGate')}</span>
          </label>

          {tray.mic_noise_gate ? (
            <label className="atray-inline-range">
              <span>{t('audioTray.gateThreshold')}</span>
              <input
                type="range"
                min={-60}
                max={-15}
                step={1}
                value={Math.round(tray.mic_noise_gate_threshold_db)}
                onChange={e =>
                  setTray(prev =>
                    prev
                      ? {...prev, mic_noise_gate_threshold_db: Number(e.target.value)}
                      : prev,
                  )
                }
                onMouseUp={e =>
                  void patchRecording('gate_db', {
                    mic_noise_gate_threshold_db: Number((e.target as HTMLInputElement).value),
                  })
                }
              />
              <span className="mono">{Math.round(tray.mic_noise_gate_threshold_db)} dB</span>
            </label>
          ) : null}

          <label className="atray-check">
            <input
              type="checkbox"
              checked={tray.mic_highpass}
              onChange={e =>
                void patchRecording('mic_hp', {mic_highpass: e.target.checked})
              }
            />
            <span>{t('audioTray.highpass')}</span>
          </label>

          <label className="atray-check">
            <input
              type="checkbox"
              checked={tray.mic_normalize}
              onChange={e =>
                void patchRecording('mic_norm', {mic_normalize: e.target.checked})
              }
            />
            <span>{t('audioTray.normalize')}</span>
          </label>

          <label className="atray-check">
            <input
              type="checkbox"
              checked={tray.mic_mono}
              onChange={e =>
                void patchRecording('mic_mono', {microphone_mono: e.target.checked})
              }
            />
            <span>{t('audioTray.monoMic')}</span>
          </label>

          <label className="atray-check">
            <input
              type="checkbox"
              checked={tray.mic_push_to_talk}
              onChange={e =>
                void patchRecording('mic_ptt', {mic_push_to_talk: e.target.checked})
              }
            />
            <span>{t('audioTray.pushToTalk')}</span>
          </label>
        </div>
      </div>

      {/* Hardware Devices Footer */}
      {!compact && tray.pipewire ? (
        <div className="atray-pw-info mono">
          <span>
            {t('audioTray.hwOutput')}: {tray.pipewire.default_sink ?? t('audioTray.none')}
          </span>
          <span>
            {t('audioTray.hwMic')}: {tray.pipewire.default_mic ?? t('audioTray.none')}
          </span>
        </div>
      ) : null}
    </div>
  );
}
