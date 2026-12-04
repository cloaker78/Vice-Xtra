import {useEffect, useRef, useState} from 'react';

import {api} from '../lib/api';
import {t} from '../lib/i18n';
import type {Clip} from '../lib/types';

interface TrackMixState {
  index: number;
  title: string;
  volume: number; // 0..2.0
  muted: boolean;
  solo: boolean;
  color: string;
}

const TRACK_COLORS = ['#60a5fa', '#22c55e', '#a855f7', '#f59e0b', '#ec4899', '#14b8a6'];

function guessTrackColor(title: string, idx: number): string {
  const low = title.toLowerCase();
  if (low.includes('discord') || low.includes('voice')) return '#a855f7';
  if (low.includes('mic')) return '#ef4444';
  if (low.includes('game')) return '#22c55e';
  if (low.includes('music')) return '#f59e0b';
  if (low.includes('sfx') || low.includes('clip')) return '#ec4899';
  return TRACK_COLORS[idx % TRACK_COLORS.length];
}

function isCombinedTitle(title: string): boolean {
  const low = title.trim().toLowerCase();
  return low.startsWith('combined') || low === 'mix' || low.includes('combined');
}

export function ViewerAudioMixer({
  clip,
  videoRef,
  masterVolume,
  masterMuted,
  onActiveChange,
  notify,
}: {
  clip: Clip;
  videoRef: React.RefObject<HTMLVideoElement | null>;
  masterVolume: number;
  masterMuted: boolean;
  onActiveChange: (active: boolean) => void;
  notify: (title: string, detail?: string, tone?: 'accent' | 'error') => void;
}) {
  const rawTracks = clip.audio_tracks ?? [];
  const hasCombinedFirst = rawTracks.length > 1 && isCombinedTitle(rawTracks[0]?.title ?? '');

  // Show individual tracks (skipping Track 0 Combined Mix when multi-track is present
  // so muting Discord/Mic actually removes it without doubling!).
  const editableTracks = hasCombinedFirst ? rawTracks.slice(1) : rawTracks;

  const [tracks, setTracks] = useState<TrackMixState[]>(() =>
    editableTracks.map((tr, i) => {
      const saved = clip.audio_mix?.[String(tr.index)];
      return {
        index: tr.index,
        title: tr.title || `Track ${tr.index + 1}`,
        volume: saved?.volume ?? 1,
        muted: saved?.muted ?? false,
        solo: false,
        color: guessTrackColor(tr.title || '', i),
      };
    }),
  );
  const [peaks, setPeaks] = useState<Record<number, number[]>>({});
  const [saving, setSaving] = useState(false);

  // Synced per-track Audio elements + WebAudio GainNodes (allows 0–200% volume!).
  const ctxRef = useRef<AudioContext | null>(null);
  const elemsRef = useRef<Map<number, {el: HTMLAudioElement; gain: GainNode}>>(new Map());
  const tracksRef = useRef(tracks);
  tracksRef.current = tracks;

  // Reset tracks when switching clip.
  useEffect(() => {
    const nextRaw = clip.audio_tracks ?? [];
    const skipFirst = nextRaw.length > 1 && isCombinedTitle(nextRaw[0]?.title ?? '');
    const list = skipFirst ? nextRaw.slice(1) : nextRaw;
    setTracks(
      list.map((tr, i) => {
        const saved = clip.audio_mix?.[String(tr.index)];
        return {
          index: tr.index,
          title: tr.title || `Track ${tr.index + 1}`,
          volume: saved?.volume ?? 1,
          muted: saved?.muted ?? false,
          solo: false,
          color: guessTrackColor(tr.title || '', i),
        };
      }),
    );
    setPeaks({});
  }, [clip.slug, clip.audio_tracks, clip.audio_mix]);

  // Fetch real FFmpeg waveforms for every editable track.
  useEffect(() => {
    let alive = true;
    for (const tr of editableTracks) {
      void api
        .clipWaveform(clip.slug, tr.index, 120)
        .then(res => {
          if (alive) setPeaks(prev => ({...prev, [tr.index]: res.peaks}));
        })
        .catch(() => {});
    }
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clip.slug, editableTracks.length]);

  // Set up synced Audio elements while mixer is mounted.
  useEffect(() => {
    onActiveChange(true);
    const AudioCtx = window.AudioContext || (window as unknown as {webkitAudioContext: typeof AudioContext}).webkitAudioContext;
    const ctx = AudioCtx ? new AudioCtx() : null;
    ctxRef.current = ctx;

    const map = new Map<number, {el: HTMLAudioElement; gain: GainNode}>();
    for (const tr of editableTracks) {
      const el = new Audio(`/api/clips/${encodeURIComponent(clip.slug)}/audio/${tr.index}`);
      el.preload = 'auto';
      el.crossOrigin = 'anonymous';
      if (ctx) {
        const src = ctx.createMediaElementSource(el);
        const gain = ctx.createGain();
        src.connect(gain);
        gain.connect(ctx.destination);
        map.set(tr.index, {el, gain});
      }
    }
    elemsRef.current = map;

    const video = videoRef.current;
    const syncPlay = () => {
      if (!video) return;
      if (ctx && ctx.state === 'suspended') void ctx.resume();
      for (const {el} of map.values()) {
        el.playbackRate = video.playbackRate;
        if (Math.abs(el.currentTime - video.currentTime) > 0.12) {
          try {
            el.currentTime = video.currentTime;
          } catch {
            // not loaded yet
          }
        }
        if (!video.paused) void el.play().catch(() => {});
      }
    };
    const syncPause = () => {
      for (const {el} of map.values()) el.pause();
    };
    const syncSeek = () => {
      if (!video) return;
      for (const {el} of map.values()) {
        try {
          el.currentTime = video.currentTime;
        } catch {
          // ignore
        }
      }
    };
    const syncRate = () => {
      if (!video) return;
      for (const {el} of map.values()) el.playbackRate = video.playbackRate;
    };

    if (video) {
      video.addEventListener('play', syncPlay);
      video.addEventListener('pause', syncPause);
      video.addEventListener('seeking', syncSeek);
      video.addEventListener('seeked', syncSeek);
      video.addEventListener('ratechange', syncRate);
      if (!video.paused) syncPlay();
    }

    const driftTimer = window.setInterval(() => {
      if (!video || video.paused) return;
      for (const {el} of map.values()) {
        if (el.readyState >= 2 && Math.abs(el.currentTime - video.currentTime) > 0.18) {
          el.currentTime = video.currentTime;
        }
      }
    }, 500);

    return () => {
      window.clearInterval(driftTimer);
      onActiveChange(false);
      if (video) {
        video.removeEventListener('play', syncPlay);
        video.removeEventListener('pause', syncPause);
        video.removeEventListener('seeking', syncSeek);
        video.removeEventListener('seeked', syncSeek);
        video.removeEventListener('ratechange', syncRate);
      }
      for (const {el} of map.values()) {
        el.pause();
        el.removeAttribute('src');
        el.load();
      }
      map.clear();
      if (ctx) void ctx.close().catch(() => {});
      ctxRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clip.slug, editableTracks.length]);

  // Apply GainNode levels on every slider/mute/solo/master change.
  useEffect(() => {
    const anySolo = tracks.some(tr => tr.solo);
    for (const tr of tracks) {
      const node = elemsRef.current.get(tr.index);
      if (!node) continue;
      const audible = !masterMuted && !tr.muted && (!anySolo || tr.solo);
      node.gain.gain.value = audible ? Math.max(0, Math.min(2, tr.volume)) * masterVolume : 0;
    }
  }, [tracks, masterVolume, masterMuted]);

  const updateTrack = (idx: number, fn: (tr: TrackMixState) => TrackMixState) => {
    setTracks(prev => prev.map(tr => (tr.index === idx ? fn(tr) : tr)));
  };

  const commitRemix = async (copy: boolean) => {
    setSaving(true);
    try {
      const anySolo = tracks.some(tr => tr.solo);
      const payload = tracks.map(tr => ({
        index: tr.index,
        volume: tr.volume,
        muted: tr.muted || (anySolo && !tr.solo),
      }));
      const res = await api.remixClip(clip.slug, {tracks: payload, copy});
      if (!res.ok) throw new Error(res.error || t('audioTray.remixErr'));
      notify(
        copy ? t('audioTray.remixCopySaved') : t('audioTray.remixApplied'),
        res.slug,
        'accent',
      );
    } catch (err) {
      notify(t('audioTray.remixErr'), (err as Error).message, 'error');
    } finally {
      setSaving(false);
    }
  };

  const resetAll = () => {
    setTracks(prev => prev.map(tr => ({...tr, volume: 1, muted: false, solo: false})));
  };

  return (
    <div className="viewer-mixer">
      <div className="viewer-mixer-head">
        <span className="eyebrow">
          {t('audioTray.viewerMixerHeading', {count: tracks.length})}
        </span>
        <div className="viewer-mixer-actions">
          <button type="button" className="btn btn-quiet btn-sm" onClick={resetAll} disabled={saving}>
            {t('audioTray.resetMix')}
          </button>
          <button
            type="button"
            className="btn btn-quiet btn-sm"
            disabled={saving}
            onClick={() => void commitRemix(false)}>
            {t('audioTray.overwriteMix')}
          </button>
          <button
            type="button"
            className="btn btn-sm"
            disabled={saving}
            onClick={() => void commitRemix(true)}>
            {saving ? t('audioTray.mixing') : t('audioTray.saveRemixCopy')}
          </button>
        </div>
      </div>

      <div className="viewer-mixer-tracks">
        {tracks.map(tr => {
          const anySolo = tracks.some(x => x.solo);
          const silenced = tr.muted || (anySolo && !tr.solo);
          const wave = peaks[tr.index];
          return (
            <div key={tr.index} className={`viewer-mixer-row ${silenced ? 'muted' : ''}`}>
              <div className="viewer-mixer-title" title={tr.title}>
                <span className="atray-dot" style={{background: tr.color}} />
                <span>{tr.title}</span>
              </div>

              <div className="viewer-mixer-ms">
                <button
                  type="button"
                  className="viewer-ms-btn mute"
                  data-active={tr.muted ? 'true' : 'false'}
                  title={t('audioTray.muteTrack')}
                  onClick={() => updateTrack(tr.index, x => ({...x, muted: !x.muted}))}>
                  M
                </button>
                <button
                  type="button"
                  className="viewer-ms-btn solo"
                  data-active={tr.solo ? 'true' : 'false'}
                  title={t('audioTray.soloTrack')}
                  onClick={() => updateTrack(tr.index, x => ({...x, solo: !x.solo}))}>
                  S
                </button>
              </div>

              <svg className="viewer-mixer-wave" viewBox="0 0 120 26" preserveAspectRatio="none">
                {(wave ?? Array.from({length: 60}, () => 0.12)).map((p, i, arr) => {
                  const h = Math.max(2, Math.round(p * 24));
                  const x = (i / arr.length) * 120;
                  const w = Math.max(0.6, 120 / arr.length - 0.35);
                  return (
                    <rect
                      key={i}
                      x={x}
                      y={(26 - h) / 2}
                      width={w}
                      height={h}
                      rx={0.5}
                      fill={tr.color}
                      opacity={silenced ? 0.25 : 0.8}
                    />
                  );
                })}
              </svg>

              <input
                type="range"
                min={0}
                max={200}
                step={5}
                value={Math.round(tr.volume * 100)}
                style={{accentColor: tr.color}}
                onChange={e =>
                  updateTrack(tr.index, x => ({...x, volume: Number(e.target.value) / 100}))
                }
              />

              <span className="mono" style={{fontSize: '0.75rem', textAlign: 'right'}}>
                {Math.round(tr.volume * 100)}%
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}
