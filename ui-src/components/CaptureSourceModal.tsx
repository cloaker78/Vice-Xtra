import {useCallback, useEffect, useMemo, useState} from 'react';
import {api} from '../lib/api';
import {t} from '../lib/i18n';
import type {CaptureTarget, OpenWindowInfo} from '../lib/types';
import {Modal} from './Modal';

interface DisplayItem {
  id: string;
  label?: string;
}

interface CaptureSourceModalProps {
  open: boolean;
  onClose: () => void;
  currentTarget: CaptureTarget | null | undefined;
  onChanged: (target: CaptureTarget | null, message: string) => void;
  onError: (message: string) => void;
}

export function CaptureSourceModal({
  open,
  onClose,
  currentTarget,
  onChanged,
  onError,
}: CaptureSourceModalProps) {
  const [windows, setWindows] = useState<OpenWindowInfo[]>([]);
  const [displays, setDisplays] = useState<DisplayItem[]>([]);
  const [isWayland, setIsWayland] = useState(false);
  const [portalSupported, setPortalSupported] = useState(false);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [query, setQuery] = useState('');

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const [winRes, dispRes] = await Promise.all([
        api.listWindows(),
        api.displays().catch(() => ({displays: [] as unknown[]})),
      ]);
      setWindows(winRes.windows ?? []);
      setIsWayland(Boolean(winRes.is_wayland));
      setPortalSupported(Boolean(winRes.portal_supported));
      const rawDisplays = Array.isArray(dispRes.displays) ? dispRes.displays : [];
      setDisplays(
        rawDisplays
          .filter((d): d is DisplayItem => Boolean(d && typeof d === 'object' && 'id' in d))
          .map(d => ({id: String(d.id), label: d.label ? String(d.label) : undefined})),
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : t('capturePicker.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [onError]);

  useEffect(() => {
    if (!open) return;
    setQuery('');
    void refresh();
  }, [open, refresh]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return windows;
    return windows.filter(
      w =>
        w.title.toLowerCase().includes(q) ||
        w.class.toLowerCase().includes(q) ||
        w.process.toLowerCase().includes(q) ||
        (w.game_name ?? '').toLowerCase().includes(q),
    );
  }, [windows, query]);

  const pickTarget = async (
    key: string,
    payload: Parameters<typeof api.setCaptureTarget>[0],
    successLabel: string,
  ) => {
    setBusyKey(key);
    try {
      const res = await api.setCaptureTarget(payload);
      if (!res.ok) {
        if (!res.canceled) {
          onError(res.error || t('capturePicker.applyFailed'));
        }
        return;
      }
      onChanged(res.capture_target ?? null, successLabel);
      onClose();
    } catch (err) {
      onError(err instanceof Error ? err.message : t('capturePicker.applyFailed'));
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <Modal
      open={open}
      title={t('capturePicker.title')}
      onClose={onClose}
      footer={
        <div className="cap-picker-footer">
          {currentTarget ? (
            <button
              type="button"
              className="btn btn-quiet"
              disabled={busyKey !== null}
              onClick={() =>
                void pickTarget('auto', {mode: 'auto'}, t('capturePicker.resetDone'))
              }>
              {t('capturePicker.resetAuto')}
            </button>
          ) : null}
          <button
            type="button"
            className="btn btn-quiet"
            disabled={loading || busyKey !== null}
            onClick={() => void refresh()}>
            {loading ? t('capturePicker.refreshing') : t('capturePicker.refresh')}
          </button>
          <button type="button" className="btn" onClick={onClose}>
            {t('capturePicker.close')}
          </button>
        </div>
      }>
      <div className="cap-picker">
        <p className="cap-picker-desc">{t('capturePicker.subtitle')}</p>

        {portalSupported ? (
          <div className="cap-picker-portal">
            <div className="cap-picker-portal-copy">
              <b>{t('capturePicker.portalTitle')}</b>
              <span>{t('capturePicker.portalHelp')}</span>
            </div>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busyKey !== null}
              onClick={() =>
                void pickTarget(
                  'portal',
                  {mode: 'portal', reset_token: true},
                  t('capturePicker.portalLocked'),
                )
              }>
              {busyKey === 'portal'
                ? t('capturePicker.portalWaiting')
                : currentTarget?.mode === 'portal'
                  ? t('capturePicker.portalRepick')
                  : t('capturePicker.portalPickBtn')}
            </button>
          </div>
        ) : null}

        {isWayland && displays.length > 0 ? (
          <div className="cap-picker-section">
            <div className="cap-picker-sec-head">
              <h3>{t('capturePicker.monitors')}</h3>
            </div>
            <div className="cap-monitor-row">
              <button
                type="button"
                className={`cap-mon-chip${!currentTarget ? ' is-pinned' : ''}`}
                disabled={busyKey !== null}
                onClick={() =>
                  void pickTarget('auto', {mode: 'auto'}, t('capturePicker.resetDone'))
                }>
                {t('capturePicker.autoDefault')}
              </button>
              {displays.map(d => {
                const isPinned =
                  currentTarget?.mode === 'monitor' && currentTarget.display === d.id;
                return (
                  <button
                    key={d.id}
                    type="button"
                    className={`cap-mon-chip${isPinned ? ' is-pinned' : ''}`}
                    disabled={busyKey !== null}
                    onClick={() =>
                      void pickTarget(
                        `mon:${d.id}`,
                        {mode: 'monitor', display: d.id},
                        t('capturePicker.lockedTo', {name: d.label || d.id}),
                      )
                    }>
                    {d.label || d.id}
                  </button>
                );
              })}
            </div>
          </div>
        ) : null}

        {isWayland ? (
          <details className="cap-picker-advanced" open={currentTarget?.mode === 'window'}>
            <summary className="cap-picker-advanced-summary">
              {t('capturePicker.openWindowsWayland')}
            </summary>
            <div className="cap-picker-section">
              <p className="cap-picker-hint">{t('capturePicker.waylandRegionHint')}</p>
              {windows.length > 5 ? (
                <input
                  type="search"
                  className="cap-picker-search"
                  value={query}
                  onChange={e => setQuery(e.target.value)}
                  placeholder={t('capturePicker.searchPlaceholder')}
                />
              ) : null}
              {loading && windows.length === 0 ? (
                <div className="cap-picker-empty">{t('capturePicker.loading')}</div>
              ) : filtered.length === 0 ? (
                <div className="cap-picker-empty">{t('capturePicker.noWindows')}</div>
              ) : (
                <div className="cap-picker-list">
                  {filtered.map(win => {
                    const isPinned =
                      currentTarget?.mode === 'window' && currentTarget.window_id === win.window_id;
                    const key = `win:${win.window_id}`;
                    return (
                      <button
                        key={win.window_id}
                        type="button"
                        className={`cap-win-row${isPinned ? ' is-pinned' : ''}`}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void pickTarget(
                            key,
                            {
                              mode: 'window',
                              window_id: win.window_id,
                              title: win.title,
                              class: win.class,
                              x: win.x,
                              y: win.y,
                              w: win.w,
                              h: win.h,
                            },
                            t('capturePicker.lockedTo', {name: win.title}),
                          )
                        }>
                        <span className="cap-win-main">
                          <b className="cap-win-title">{win.title}</b>
                          <span className="cap-win-sub mono">
                            {win.game_name || win.class || win.process} · {win.w}×{win.h}
                            {win.monitor ? ` · ${win.monitor}` : ''}
                          </span>
                        </span>
                        <span className="cap-win-badges">
                          {isPinned ? (
                            <span className="cap-badge cap-badge-accent">{t('capturePicker.locked')}</span>
                          ) : null}
                          {win.is_game ? (
                            <span className="cap-badge cap-badge-game">{t('capturePicker.game')}</span>
                          ) : null}
                          {win.fullscreen ? (
                            <span className="cap-badge">{t('capturePicker.fullscreen')}</span>
                          ) : null}
                          {busyKey === key ? (
                            <span className="cap-badge">{t('capturePicker.picking')}</span>
                          ) : null}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          </details>
        ) : (
          <>
            <div className="cap-picker-section">
              <div className="cap-picker-sec-head">
                <h3>{t('capturePicker.openWindows')}</h3>
                {windows.length > 5 ? (
                  <input
                    type="search"
                    className="cap-picker-search"
                    value={query}
                    onChange={e => setQuery(e.target.value)}
                    placeholder={t('capturePicker.searchPlaceholder')}
                  />
                ) : null}
              </div>

              {loading && windows.length === 0 ? (
                <div className="cap-picker-empty">{t('capturePicker.loading')}</div>
              ) : filtered.length === 0 ? (
                <div className="cap-picker-empty">{t('capturePicker.noWindows')}</div>
              ) : (
                <div className="cap-picker-list">
                  {filtered.map(win => {
                    const isPinned =
                      currentTarget?.mode === 'window' && currentTarget.window_id === win.window_id;
                    const key = `win:${win.window_id}`;
                    return (
                      <button
                        key={win.window_id}
                        type="button"
                        className={`cap-win-row${isPinned ? ' is-pinned' : ''}`}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void pickTarget(
                            key,
                            {
                              mode: 'window',
                              window_id: win.window_id,
                              title: win.title,
                              class: win.class,
                              x: win.x,
                              y: win.y,
                              w: win.w,
                              h: win.h,
                            },
                            t('capturePicker.lockedTo', {name: win.title}),
                          )
                        }>
                        <span className="cap-win-main">
                          <b className="cap-win-title">{win.title}</b>
                          <span className="cap-win-sub mono">
                            {win.game_name || win.class || win.process} · {win.w}×{win.h}
                            {win.monitor ? ` · ${win.monitor}` : ''}
                          </span>
                        </span>
                        <span className="cap-win-badges">
                          {isPinned ? (
                            <span className="cap-badge cap-badge-accent">{t('capturePicker.locked')}</span>
                          ) : null}
                          {win.is_game ? (
                            <span className="cap-badge cap-badge-game">{t('capturePicker.game')}</span>
                          ) : null}
                          {win.fullscreen ? (
                            <span className="cap-badge">{t('capturePicker.fullscreen')}</span>
                          ) : null}
                          {busyKey === key ? (
                            <span className="cap-badge">{t('capturePicker.picking')}</span>
                          ) : null}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            {displays.length > 0 ? (
              <div className="cap-picker-section">
                <div className="cap-picker-sec-head">
                  <h3>{t('capturePicker.monitors')}</h3>
                </div>
                <div className="cap-monitor-row">
                  <button
                    type="button"
                    className={`cap-mon-chip${!currentTarget ? ' is-pinned' : ''}`}
                    disabled={busyKey !== null}
                    onClick={() =>
                      void pickTarget('auto', {mode: 'auto'}, t('capturePicker.resetDone'))
                    }>
                    {t('capturePicker.autoDefault')}
                  </button>
                  {displays.map(d => {
                    const isPinned =
                      currentTarget?.mode === 'monitor' && currentTarget.display === d.id;
                    return (
                      <button
                        key={d.id}
                        type="button"
                        className={`cap-mon-chip${isPinned ? ' is-pinned' : ''}`}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void pickTarget(
                            `mon:${d.id}`,
                            {mode: 'monitor', display: d.id},
                            t('capturePicker.lockedTo', {name: d.label || d.id}),
                          )
                        }>
                        {d.label || d.id}
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : null}
          </>
        )}
      </div>
    </Modal>
  );
}
