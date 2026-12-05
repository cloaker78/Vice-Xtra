import {useMemo, useState} from 'react';

import {useStore} from '../state/store';
import {useClipActions} from '../state/clipActions';
import {useImageActions} from '../state/imageActions';
import {api} from '../lib/api';
import {t} from '../lib/i18n';
import {ClipCard} from '../components/ClipCard';
import {ImageCard} from '../components/ImageCard';
import {ContextMenu} from '../components/ContextMenu';
import {PlaylistModal, type PlaylistDraft} from '../components/PlaylistModal';
import {Modal} from '../components/Modal';
import {IconMore, IconWarning} from '../components/Icons';

export function Clips() {
  const {state, dispatch, visibleClips, visibleImages, hotkey, notify, refreshPlaylists} =
    useStore();
  const {playlists, currentPlaylistId, searchQuery, recentNew, status, config} = state;

  const playlist = currentPlaylistId
    ? (playlists.find(p => p.id === currentPlaylistId) ?? null)
    : null;

  const {actions, overlays} = useClipActions();
  // A playlist holds both kinds. All Clips stays clips only, and the Images
  // section stays images only, so this is the one screen that shows a mix.
  const images = playlist ? visibleImages : [];
  const {actions: imageActions, overlays: imageOverlays} = useImageActions();
  const [editingPlaylist, setEditingPlaylist] = useState<'new' | 'edit' | null>(null);
  const [confirmPlaylistDelete, setConfirmPlaylistDelete] = useState(false);
  const [playlistMenu, setPlaylistMenu] = useState<{x: number; y: number} | null>(null);
  const [filterMode, setFilterMode] = useState<'all' | 'favorites' | 'multitrack' | 'sessions'>('all');
  const [sortMode, setSortMode] = useState<'newest' | 'oldest' | 'longest' | 'largest' | 'views'>('newest');
  const [groupByGame, setGroupByGame] = useState(false);
  const [selectMode, setSelectMode] = useState(false);
  const [selectedSlugs, setSelectedSlugs] = useState<string[]>([]);
  const [batchBusy, setBatchBusy] = useState(false);

  const displayedClips = useMemo(() => {
    let list = visibleClips;
    if (filterMode === 'favorites') list = list.filter(c => Boolean(c.favorite));
    else if (filterMode === 'multitrack') list = list.filter(c => (c.audio_tracks?.length ?? 0) > 1);
    else if (filterMode === 'sessions') list = list.filter(c => c.slug.startsWith('Vice_Session_'));
    const sorted = [...list];
    if (sortMode === 'oldest') sorted.sort((a, b) => a.created_at.localeCompare(b.created_at));
    else if (sortMode === 'longest') sorted.sort((a, b) => (b.duration ?? 0) - (a.duration ?? 0));
    else if (sortMode === 'largest') sorted.sort((a, b) => (b.size ?? 0) - (a.size ?? 0));
    else if (sortMode === 'views') sorted.sort((a, b) => (b.views ?? 0) - (a.views ?? 0));
    return sorted;
  }, [visibleClips, filterMode, sortMode]);

  const groupedByGame = useMemo(() => {
    if (!groupByGame || playlist) return null;
    const map = new Map<string, typeof displayedClips>();
    for (const clip of displayedClips) {
      const label = (clip.game || '').trim() || t('gameOrg.uncategorized');
      const bucket = map.get(label);
      if (bucket) bucket.push(clip);
      else map.set(label, [clip]);
    }
    const uncat = t('gameOrg.uncategorized');
    return Array.from(map.entries()).sort(([a], [b]) => {
      if (a === uncat && b !== uncat) return 1;
      if (b === uncat && a !== uncat) return -1;
      return a.localeCompare(b);
    });
  }, [displayedClips, groupByGame, playlist]);

  const toggleSlug = (slug: string) => {
    setSelectedSlugs(prev => (prev.includes(slug) ? prev.filter(s => s !== slug) : [...prev, slug]));
  };

  const runBatch = async (action: 'delete' | 'favorite' | 'unfavorite' | 'add_playlist', playlistId?: string) => {
    if (!selectedSlugs.length || batchBusy) return;
    setBatchBusy(true);
    try {
      const res = await api.batchClips({action, slugs: selectedSlugs, playlist_id: playlistId});
      if (!res.ok) throw new Error(res.error || t('clips.batchErr'));
      notify({
        kind: 'info',
        title: t('clips.batchDone', {count: res.count}),
        tone: 'accent',
        holdMs: 3000,
      });
      setSelectedSlugs([]);
      if (action === 'delete') setSelectMode(false);
    } catch (err) {
      notify({kind: 'error', title: t('clips.batchErr'), detail: (err as Error).message, tone: 'error', holdMs: 6000});
    } finally {
      setBatchBusy(false);
    }
  };

  const fail = (title: string) => (err: Error) =>
    notify({kind: 'error', title, detail: err.message, tone: 'error', holdMs: 7000});

  const submitPlaylist = async (draft: PlaylistDraft) => {
    if (editingPlaylist === 'edit' && playlist) {
      const result = await api.updatePlaylist(playlist.id, draft);
      if (result.ok === false) throw new Error(result.error || t('clips.errUpdatePlaylist'));
      await refreshPlaylists();
      notify({kind: 'info', title: t('clips.playlistUpdated'), tone: 'accent', holdMs: 3000});
    } else {
      const result = await api.createPlaylist(draft);
      if (result.ok === false) throw new Error(result.error || t('clips.errCreatePlaylist'));
      await refreshPlaylists();
      dispatch({type: 'setView', view: 'clips', playlistId: result.playlist.id});
      notify({
        kind: 'info',
        title: t('clips.playlistCreated', {name: draft.name}),
        tone: 'accent',
        holdMs: 3500,
      });
    }
    setEditingPlaylist(null);
  };

  const title = playlist ? playlist.name : t('clips.allClips');
  const count = displayedClips.length;
  const query = searchQuery.trim();
  const subtitle = query
    ? t('clips.countMatches', {count, query})
    : t('clips.countClips', {count});
  const empty = count === 0 && images.length === 0;
  const isAuto = playlist?.kind === 'auto';

  return (
    <div className="clips">
      <header className="clips-head">
        <div className="clips-title">
          <h1>
            {playlist?.emoji ? <span className="clips-emoji">{playlist.emoji}</span> : null}
            {title}
          </h1>
          <p>{subtitle}</p>
        </div>

        <div className="clips-tools">
          {playlist ? (
            <button
              type="button"
              className="btn btn-quiet btn-icon-only"
              title={t('clips.playlistOptions')}
              aria-label={t('clips.playlistOptions')}
              onClick={e => {
                const r = e.currentTarget.getBoundingClientRect();
                setPlaylistMenu({x: r.right - 200, y: r.bottom + 6});
              }}>
              <IconMore size={16} />
            </button>
          ) : null}
          <button type="button" className="btn btn-quiet" onClick={() => setEditingPlaylist('new')}>
            {t('clips.newPlaylist')}
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => void api.triggerClip().catch(fail(t('clips.errSaveClip')))}>
            {t('clips.saveClip')}
          </button>
        </div>
      </header>

      {status.hotkeys_available === false ? (
        <div className="banner" data-tone="warning" role="status">
          <IconWarning size={17} className="banner-icon" />
          <div className="banner-text">
            <strong>{t('clips.hotkeysUnavailableTitle')}</strong>
            <span>{t('clips.hotkeysUnavailableBody', {hotkey})}</span>
          </div>
        </div>
      ) : null}

      {visibleClips.length > 0 ? (
        <div className="clips-toolbar">
          <div className="clips-filter-pills">
            {(['all', 'favorites', 'multitrack', 'sessions'] as const).map(mode => (
              <button
                key={mode}
                type="button"
                className="clips-pill"
                data-active={filterMode === mode ? 'true' : 'false'}
                onClick={() => setFilterMode(mode)}>
                {t(`clips.filter_${mode}`)}
              </button>
            ))}
          </div>
          <div className="clips-sort-row">
            {!playlist ? (
              <button
                type="button"
                className="clips-pill"
                data-active={groupByGame ? 'true' : 'false'}
                onClick={() => setGroupByGame(v => !v)}>
                {t('gameOrg.groupByGame')}
              </button>
            ) : null}
            <select
              aria-label={t('clips.sortLabel')}
              value={sortMode}
              onChange={e => setSortMode(e.target.value as typeof sortMode)}>
              <option value="newest">{t('clips.sortNewest')}</option>
              <option value="oldest">{t('clips.sortOldest')}</option>
              <option value="longest">{t('clips.sortLongest')}</option>
              <option value="largest">{t('clips.sortLargest')}</option>
              <option value="views">{t('clips.sortViews')}</option>
            </select>
            <button
              type="button"
              className={selectMode ? 'btn btn-sm' : 'btn btn-quiet btn-sm'}
              onClick={() => {
                setSelectMode(v => !v);
                setSelectedSlugs([]);
              }}>
              {selectMode ? t('clips.doneSelecting') : t('clips.selectMultiple')}
            </button>
          </div>
        </div>
      ) : null}

      {selectMode ? (
        <div className="clips-batch-bar">
          <span>{t('clips.selectedCount', {count: selectedSlugs.length})}</span>
          <div className="clips-sort-row">
            <button
              type="button"
              className="btn btn-quiet btn-sm"
              onClick={() =>
                setSelectedSlugs(
                  selectedSlugs.length === displayedClips.length
                    ? []
                    : displayedClips.map(c => c.slug),
                )
              }>
              {selectedSlugs.length === displayedClips.length ? t('clips.selectNone') : t('clips.selectAll')}
            </button>
            <button
              type="button"
              className="btn btn-quiet btn-sm"
              disabled={!selectedSlugs.length || batchBusy}
              onClick={() => void runBatch('favorite')}>
              ★ {t('clips.favorite')}
            </button>
            <button
              type="button"
              className="btn btn-danger-solid btn-sm"
              disabled={!selectedSlugs.length || batchBusy}
              onClick={() => void runBatch('delete')}>
              {t('common.delete')}
            </button>
          </div>
        </div>
      ) : null}

      {empty ? (
        <p className="home-empty">
          {query
            ? t('clips.emptySearch', {query})
            : playlist
              ? t('clips.emptyPlaylist')
              : t('clips.emptyLibrary', {
                  hotkey,
                  duration: config?.recording?.clip_duration ?? 20,
                })}
        </p>
      ) : null}

      {count > 0 ? (
        groupedByGame ? (
          groupedByGame.map(([gameName, groupClips]) => (
            <section key={gameName} className="clips-game-group">
              <h2 className="clips-section">
                {gameName} <span className="mono">({groupClips.length})</span>
              </h2>
              <div className="clip-grid">
                {groupClips.map(clip => (
                  <ClipCard
                    key={clip.slug}
                    clip={clip}
                    draggable={!selectMode}
                    selectable={selectMode}
                    selected={selectedSlugs.includes(clip.slug)}
                    onToggleSelect={toggleSlug}
                    isNew={recentNew.includes(clip.slug)}
                    actions={actions}
                  />
                ))}
              </div>
            </section>
          ))
        ) : (
          <div className="clip-grid">
            {displayedClips.map(clip => (
              <ClipCard
                key={clip.slug}
                clip={clip}
                draggable={!selectMode}
                selectable={selectMode}
                selected={selectedSlugs.includes(clip.slug)}
                onToggleSelect={toggleSlug}
                isNew={recentNew.includes(clip.slug)}
                actions={actions}
              />
            ))}
          </div>
        )
      ) : null}

      {images.length > 0 ? (
        <>
          <h2 className="clips-section">{t('clips.imagesHeading', {count: images.length})}</h2>
          <div className="clip-grid">
            {images.map(image => (
              <ImageCard key={image.slug} image={image} draggable actions={imageActions} />
            ))}
          </div>
        </>
      ) : null}

      {playlistMenu && playlist ? (
        <ContextMenu
          at={playlistMenu}
          heading={playlist.name}
          emptyLabel={t('common.noActions')}
          onClose={() => setPlaylistMenu(null)}
          items={[
            {
              id: 'edit',
              label: t('clips.editPlaylist'),
              onSelect: () => setEditingPlaylist('edit'),
            },
            {
              id: 'delete',
              label: t('clips.deletePlaylist'),
              danger: true,
              onSelect: () => setConfirmPlaylistDelete(true),
            },
          ]}
        />
      ) : null}

      <PlaylistModal
        open={editingPlaylist !== null}
        editing={editingPlaylist === 'edit' ? playlist : null}
        onClose={() => setEditingPlaylist(null)}
        onSubmit={submitPlaylist}
      />

      <Modal
        open={confirmPlaylistDelete}
        title={t('clips.confirmDeleteTitle')}
        onClose={() => setConfirmPlaylistDelete(false)}
        footer={
          <>
            <button
              type="button"
              className="btn btn-quiet"
              onClick={() => setConfirmPlaylistDelete(false)}>
              {t('common.keepIt')}
            </button>
            <button
              type="button"
              className="btn btn-danger-solid"
              onClick={() => {
                setConfirmPlaylistDelete(false);
                if (!playlist) return;
                void api
                  .deletePlaylist(playlist.id)
                  .then(async () => {
                    await refreshPlaylists();
                    dispatch({type: 'setView', view: 'clips', playlistId: null});
                    notify({
                      kind: 'info',
                      title: t('clips.playlistDeleted'),
                      tone: 'neutral',
                      holdMs: 3000,
                    });
                  })
                  .catch(fail(t('clips.errDeletePlaylist')));
              }}>
              {t('common.delete')}
            </button>
          </>
        }>
        <p>
          {t('clips.confirmDeleteBody')}
          {isAuto ? t('clips.confirmDeleteAuto') : ''}
        </p>
      </Modal>

      {overlays}
      {imageOverlays}
    </div>
  );
}
