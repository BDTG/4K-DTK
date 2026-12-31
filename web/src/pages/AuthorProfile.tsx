import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useLocation, useParams, useSearchParams } from 'wouter'

import {
  Button,
  Card,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  Input,
  Modal,
  Skeleton,
  useToast,
} from '@/components'
import { useApiMutation, useApiQuery, useFormatters, useInvalidate, useSession } from '@/hooks'
import { apiDelete, apiGet, apiPost } from '@/lib/api'
import { patchParams } from '@/lib/contentLinks'
import { paths } from '@/lib/endpoints'
import { atLeast } from '@/lib/roles'

import { openedFrom, keyOf, type ArchivedRow } from './Library'
import {
  AUTHOR_PAGE_LIMIT,
  AuthorAvatar,
  VerifiedBadge,
  type AuthorsPage,
} from './LibraryAuthors'
import { PostDrawer } from './PostDrawer'
import styles from './Authors.module.css'

/**
 * One author's profile, drawn with the grammar both platforms use: face and
 * bio on top, the counts beside the face, then a tabbed grid underneath.
 *
 * A side account (alias) keeps this page as its own, but says whose side
 * account it is and links to the main account, where its posts are shown; its
 * grid is not repeated here. The main account lists its side accounts beside
 * the name with a remove button, and its tiles tag posts written by one.
 */

interface AuthorPostsPage {
  items: ArchivedRow[]
  cursor: string | null
  has_more: boolean
}

type ProfileTab = 'posts' | 'stories'

interface ExtraPages {
  key: string
  rows: ArchivedRow[]
  /** undefined: only the first page has been asked for so far. */
  cursor: string | null | undefined
  loading: boolean
  error: unknown
}

interface WatchlistPage {
  items: { id: string; platform: string; kind: string; target_id: string }[]
}

/** Shares the cache key with the Watchlist page. */
const WATCHLIST_KEY = ['admin', 'watchlist'] as const

const NO_EXTRA: ExtraPages = {
  key: '',
  rows: [],
  cursor: undefined,
  loading: false,
  error: null,
}

function profilePath(platform: string, uid: string): string {
  return `/library/author/${encodeURIComponent(platform)}/${encodeURIComponent(uid)}`
}

export default function AuthorProfile() {
  const { t } = useTranslation(['console', 'common'])
  const toast = useToast()
  const invalidate = useInvalidate()
  const { platform, uid } = useParams<{ platform: string; uid: string }>()
  const [params, setParams] = useSearchParams()
  const [location, navigate] = useLocation()
  const [tab, setTab] = useState<ProfileTab>('posts')
  const opened = openedFrom(params)

  const scopeKey = `${platform}|${uid}|${tab}`
  const [extra, setExtra] = useState<ExtraPages>(NO_EXTRA)
  const current = extra.key === scopeKey ? extra : NO_EXTRA

  const authorQuery = useApiQuery<AuthorsPage>({
    key: ['archive', 'author', platform, uid],
    path: paths.archive.authors,
    params: { platform, author_uid: uid, limit: '1' },
  })
  const author = authorQuery.data?.items[0] ?? null
  const aliasOf = author?.alias_of ?? null
  const aliases = author?.aliases ?? []

  const queryParams = {
    platform,
    author_uid: uid,
    story: tab === 'stories' ? 'true' : 'false',
    limit: String(AUTHOR_PAGE_LIMIT),
  }
  const list = useApiQuery<AuthorPostsPage>({
    key: ['archive', 'author-posts', platform, uid, tab],
    path: paths.archive.list,
    params: queryParams,
    enabled: Boolean(platform && uid) && !aliasOf,
  })

  const rows = [...(list.data?.items ?? []), ...current.rows]
  const cursor = current.cursor !== undefined ? current.cursor : (list.data?.cursor ?? null)
  const hasMore =
    current.cursor !== undefined ? current.cursor !== null : Boolean(list.data?.has_more)

  const listed = opened ? (rows.find((row) => keyOf(row) === keyOf(opened)) ?? null) : null

  const closePost = () => {
    setParams((prev) => patchParams(prev, { post: null }), { replace: true })
  }

  const openPost = (row: ArchivedRow) => {
    setParams((prev) => patchParams(prev, { post: keyOf(row) }))
  }

  const [confirmingDelete, setConfirmingDelete] = useState<ArchivedRow | null>(null)
  const formatters = useFormatters()

  // --- delete post ---------------------------------------------------------
  const destroyPost = useApiMutation<{ deleted: number; freed_bytes: number }, ArchivedRow>(
    (row) =>
      apiPost(paths.archive.delete, {
        items: [{ platform: row.platform, content_id: row.content_id }],
        media: true,
      }),
    {
      onSuccess: (result, row) => {
        if (opened && keyOf(opened) === keyOf(row)) closePost()
        setConfirmingDelete(null)
        void invalidate(['archive'])
        toast.success(
          t('library.toast.deleted', {
            count: result.deleted,
            size: formatters.bytes(result.freed_bytes),
          }),
        )
      },
      onError: (error) => {
        toast.apiError(error, t('library.toast.deleteFailed'))
      },
    },
  )

  const session = useSession()
  const canDeletePost = atLeast(session.data?.role, 'operator')

  // --- watchlist ------------------------------------------------------------
  const canManageWatchlist = atLeast(session.data?.role, 'operator')
  // Only Douyin profiles carry the sec_user_id the watchlist keys an author
  // by; TikTok archive rows are keyed by numeric id instead.
  const canWatch = canManageWatchlist && platform === 'douyin'
  const watchlistQuery = useApiQuery<WatchlistPage>({
    key: WATCHLIST_KEY,
    path: paths.watchlist.list,
    enabled: canWatch && Boolean(author),
  })
  const watchedEntry = (watchlistQuery.data?.items ?? []).find(
    (row) => row.platform === platform && row.kind === 'author' && row.target_id === uid,
  )

  const addToWatchlist = useApiMutation<unknown, void>(
    () =>
      apiPost(paths.watchlist.create, {
        platform,
        kind: 'author',
        target_id: uid,
        label: author?.nickname ?? undefined,
      }),
    {
      onSuccess: () => {
        void invalidate(WATCHLIST_KEY)
        toast.success(t('watchlist.toast.added'))
      },
      onError: (error) => {
        // A duplicate (the target was added in another tab) is fixed by
        // refreshing the list so the button flips to its watched state.
        void watchlistQuery.refetch()
        toast.apiError(error, t('library.profile.watchAddFailed'))
      },
    },
  )

  const backfillAll = useApiMutation<{ task_id?: string }, void>(
    () =>
      apiPost(
        paths.archive.backfill,
        { platform, author_id: uid, pages: 0 },
        { awaitTask: false },
      ),
    {
      onSuccess: () => {
        toast.success(t('library.toast.backfillStarted'), {
          description: author?.nickname || uid,
        })
      },
      onError: (error) => {
        toast.apiError(error)
      },
    },
  )

  // --- alias linking -------------------------------------------------------
  const [aliasOpen, setAliasOpen] = useState(false)
  const [aliasPickSearch, setAliasPickSearch] = useState('')
  const candidates = useApiQuery<AuthorsPage>({
    key: ['archive', 'authors', 'alias-pick'],
    path: paths.archive.authors,
    params: { limit: '200' },
    enabled: aliasOpen,
  })
  const mainCandidates = (candidates.data?.items ?? []).filter((item) => {
    if (item.uid === uid || item.alias_of) return false
    const needle = aliasPickSearch.trim().toLowerCase()
    if (!needle) return true
    return (
      item.nickname.toLowerCase().includes(needle) ||
      (item.unique_id ?? '').toLowerCase().includes(needle)
    )
  })

  const linkAlias = useApiMutation<void, { mainUid: string; mainNickname: string }>(
    (vars) => apiPost(paths.archive.alias(platform, uid), { main_uid: vars.mainUid }),
    {
      onSuccess: (_result, vars) => {
        setAliasOpen(false)
        setAliasPickSearch('')
        void invalidate(['archive'])
        toast.success(t('library.profile.aliasLinked', { name: vars.mainNickname }))
      },
      onError: (error) => {
        toast.apiError(error, t('library.profile.aliasLinkFailed'))
      },
    },
  )

  const unlinkAlias = useApiMutation<{ removed: boolean }, string>(
    (aliasUid) => apiDelete(paths.archive.alias(platform, aliasUid)),
    {
      onSuccess: () => {
        void invalidate(['archive'])
        toast.success(t('library.profile.aliasRemoved'))
      },
      onError: (error) => {
        toast.apiError(error)
      },
    },
  )

  async function loadMore() {
    if (!cursor || current.loading) return
    const before = current
    setExtra({ key: scopeKey, rows: before.rows, cursor: before.cursor, loading: true, error: null })
    try {
      const page = await apiGet<AuthorPostsPage>(paths.archive.list, {
        params: { ...queryParams, cursor },
      })
      setExtra({
        key: scopeKey,
        rows: [...before.rows, ...page.items],
        cursor: page.cursor,
        loading: false,
        error: null,
      })
    } catch (error) {
      setExtra({
        key: scopeKey,
        rows: before.rows,
        cursor: before.cursor,
        loading: false,
        error,
      })
    }
  }

  const aliasUids = new Set(aliases.map((alias) => alias.uid))
  const mainName = aliasOf ? (aliasOf.nickname ?? aliasOf.uid) : ''

  return (
    <div className="u-page">
      <Link href="/library" className={styles.backLink}>
        {t('library.profile.back')}
      </Link>

      {authorQuery.isLoading ? (
        <Skeleton height={176} radius="var(--radius-lg)" />
      ) : authorQuery.error ? (
        <ErrorState
          error={authorQuery.error}
          onRetry={() => {
            void authorQuery.refetch()
          }}
        />
      ) : !author ? (
        <Card>
          <EmptyState
            title={t('library.profile.notFoundTitle')}
            description={t('library.profile.notFoundDescription')}
            action={
              <Link href="/library" className={styles.backLink}>
                {t('library.profile.back')}
              </Link>
            }
          />
        </Card>
      ) : (
        <>
          <header className={styles.profileHeader}>
            <AuthorAvatar name={author.nickname} url={author.avatar_url} large />
            <div className={styles.profileMain}>
              <div className={styles.nameRow}>
                <h1 className={styles.profileName}>{author.nickname}</h1>
                {author.verified ? (
                  <VerifiedBadge
                    className={styles.verifiedInline}
                    label={t('library.authors.verified')}
                  />
                ) : null}
                {author.unique_id ? (
                  <span className={styles.handle}>@{author.unique_id}</span>
                ) : null}
              </div>

              {aliasOf ? (
                <div className={styles.aliasRow}>
                  <Link
                    href={profilePath(platform, aliasOf.uid)}
                    className={`${styles.aliasChip} ${styles.aliasChipPlain}`}
                  >
                    {t('library.profile.aliasOf', { name: mainName })}
                  </Link>
                </div>
              ) : null}

              {aliases.length > 0 ? (
                <div className={styles.aliasRow}>
                  <span className={styles.aliasLabel}>{t('library.profile.aliasesLabel')}</span>
                  {aliases.map((alias) => (
                    <span key={alias.uid} className={styles.aliasChip}>
                      <Link
                        href={profilePath(platform, alias.uid)}
                        className={styles.aliasChipLink}
                      >
                        {alias.nickname}
                      </Link>
                      <button
                        type="button"
                        className={styles.aliasRemove}
                        aria-label={`${t('library.profile.unlinkAlias')}: ${alias.nickname}`}
                        title={t('library.profile.unlinkAlias')}
                        disabled={unlinkAlias.isPending}
                        onClick={() => {
                          unlinkAlias.mutate(alias.uid)
                        }}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              ) : null}

              <div className={styles.stats}>
                <span className={styles.stat}>
                  <strong>
                    {showsMergedTotal(author)
                      ? `${compactCount(author.posts)} / ${compactCount(
                          mergedContentCount(author),
                        )}`
                      : compactCount(author.posts)}
                  </strong>
                  {mergedContentCount(author) !== null
                    ? t('library.profile.stats.postsSavedTotal')
                    : t('library.profile.stats.postsSaved')}
                </span>
                <span className={styles.stat}>
                  <strong>{compactCount(author.stories)}</strong>
                  {t('library.profile.stats.stories')}
                </span>
                {author.follower_count !== null && author.follower_count > 0 ? (
                  <span className={styles.stat}>
                    <strong>{compactCount(author.follower_count)}</strong>
                    {t('library.profile.stats.followers')}
                  </span>
                ) : null}
                {author.total_digg !== null && author.total_digg > 0 ? (
                  <span className={styles.stat}>
                    <strong>{compactCount(author.total_digg)}</strong>
                    {t('library.profile.stats.likes')}
                  </span>
                ) : null}
              </div>

              {author.signature?.trim() ? (
                <p className={styles.bio}>{author.signature}</p>
              ) : null}

              <div className={styles.profileActions}>
                {author.web_url ? (
                  <a
                    className={styles.externalLink}
                    href={author.web_url}
                    target="_blank"
                    rel="noreferrer noopener"
                  >
                    {t('library.profile.openOn', { platform: author.platform })}
                  </a>
                ) : null}
                {platform === 'douyin' ? (
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={backfillAll.isPending}
                    title={t('library.profile.fetchAllHint')}
                    onClick={() => {
                      backfillAll.mutate()
                    }}
                  >
                    {t('library.profile.fetchAll')}
                  </Button>
                ) : null}
                {canWatch ? (
                  watchedEntry ? (
                    <Link href="/watchlist" className={styles.watchLink}>
                      {t('library.profile.inWatchlist')}
                    </Link>
                  ) : (
                    <Button
                      size="sm"
                      variant="secondary"
                      loading={addToWatchlist.isPending}
                      onClick={() => {
                        addToWatchlist.mutate()
                      }}
                    >
                      {t('library.profile.addToWatchlist')}
                    </Button>
                  )
                ) : null}
                {!aliasOf ? (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      setAliasOpen(true)
                    }}
                  >
                    {t('library.profile.linkAsAlias')}
                  </Button>
                ) : null}
              </div>
            </div>
          </header>

          {aliasOf ? (
            <Card>
              <EmptyState
                title={t('library.profile.mergedTitle', { name: mainName })}
                description={t('library.profile.mergedDescription', { name: mainName })}
                action={
                  <Link href={profilePath(platform, aliasOf.uid)} className={styles.backLink}>
                    {t('library.profile.openMain', { name: mainName })}
                  </Link>
                }
              />
            </Card>
          ) : (
            <>
              <div
                className={styles.profileTabs}
                role="tablist"
                aria-label={t('library.profile.tabsLabel')}
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === 'posts'}
                  className={
                    tab === 'posts'
                      ? `${styles.profileTab} ${styles.profileTabActive}`
                      : styles.profileTab
                  }
                  onClick={() => {
                    setTab('posts')
                  }}
                >
                  {t('library.profile.tab.posts')}
                  <span className={styles.tabCount}>
                    {showsMergedTotal(author) ? `${author.posts} / ${mergedContentCount(author)}` : author.posts}
                  </span>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === 'stories'}
                  className={
                    tab === 'stories'
                      ? `${styles.profileTab} ${styles.profileTabActive}`
                      : styles.profileTab
                  }
                  onClick={() => {
                    setTab('stories')
                  }}
                >
                  {t('library.profile.tab.stories')}
                  <span className={styles.tabCount}>{author.stories}</span>
                </button>
              </div>

              {list.isLoading ? (
                <div className={styles.tileGrid}>
                  {Array.from({ length: 6 }, (_, index) => (
                    <Skeleton key={index} height={260} />
                  ))}
                </div>
              ) : list.error ? (
                <ErrorState
                  error={list.error}
                  onRetry={() => {
                    void list.refetch()
                  }}
                />
              ) : rows.length === 0 ? (
                <Card>
                  <EmptyState
                    title={
                      tab === 'stories'
                        ? t('library.profile.storiesEmptyTitle')
                        : t('library.profile.emptyTitle')
                    }
                    description={
                      tab === 'stories'
                        ? t('library.profile.storiesEmptyDescription')
                        : t('library.profile.emptyDescription')
                    }
                  />
                </Card>
              ) : (
                <>
                  <div className={styles.tileGrid}>
                    {rows.map((row) => (
                      <PostTile
                        key={`${row.platform}:${row.content_id}`}
                        row={row}
                        href={`${location}?post=${encodeURIComponent(keyOf(row))}`}
                        aliasName={aliasUids.has(row.author.uid) ? row.author.nickname : null}
                        onOpen={() => {
                          openPost(row)
                        }}
                        onDelete={
                          canDeletePost
                            ? () => {
                                setConfirmingDelete(row)
                              }
                            : undefined
                        }
                      />
                    ))}
                  </div>
                  {hasMore && !current.error ? (
                    <div className={styles.loadMoreRow}>
                      <Button
                        variant="secondary"
                        loading={current.loading}
                        onClick={() => {
                          void loadMore()
                        }}
                      >
                        {t('library.profile.loadMore')}
                      </Button>
                    </div>
                  ) : null}
                  {current.error ? (
                    <p className={styles.moreHint} role="alert">
                      {t('library.profile.loadMoreError')}
                    </p>
                  ) : null}
                </>
              )}
            </>
          )}

          <PostDrawer
            opened={opened}
            listed={listed}
            listLoading={list.isLoading}
            onClose={closePost}
            onAuthor={closePost}
            onTag={(tag) => {
              navigate(`/library?tag=${encodeURIComponent(tag)}`)
            }}
          />

          <ConfirmDialog
            open={confirmingDelete !== null}
            danger
            title={t('library.profile.deletePostTitle')}
            description={t('library.profile.deletePostBody')}
            confirmLabel={t('library.delete.action')}
            loading={destroyPost.isPending}
            onConfirm={() => {
              if (confirmingDelete) destroyPost.mutate(confirmingDelete)
            }}
            onCancel={() => {
              setConfirmingDelete(null)
            }}
          />

          <Modal
            open={aliasOpen}
            onClose={() => {
              setAliasOpen(false)
            }}
            title={t('library.profile.aliasPickTitle')}
            description={t('library.profile.aliasPickDescription')}
            footer={
              <Button
                variant="secondary"
                onClick={() => {
                  setAliasOpen(false)
                }}
              >
                {t('library.profile.aliasPickCancel')}
              </Button>
            }
          >
            <div className={styles.aliasPick}>
              <Input
                value={aliasPickSearch}
                onChange={(event) => {
                  setAliasPickSearch(event.target.value)
                }}
                placeholder={t('library.profile.aliasPickPlaceholder')}
                aria-label={t('library.profile.aliasPickPlaceholder')}
              />
              {candidates.isLoading ? (
                <Skeleton height={120} />
              ) : mainCandidates.length === 0 ? (
                <p className="u-xs u-muted">{t('library.profile.aliasPickEmpty')}</p>
              ) : (
                <div className={styles.aliasPickList}>
                  {mainCandidates.map((candidate) => (
                    <button
                      key={`${candidate.platform}:${candidate.uid}`}
                      type="button"
                      className={styles.aliasPickRow}
                      disabled={linkAlias.isPending}
                      onClick={() => {
                        linkAlias.mutate({
                          mainUid: candidate.uid,
                          mainNickname: candidate.nickname,
                        })
                      }}
                    >
                      <AuthorAvatar
                        name={candidate.nickname}
                        url={candidate.avatar_url}
                        className={styles.aliasPickAvatar}
                      />
                      <span className={styles.aliasPickName}>
                        <strong>{candidate.nickname}</strong>
                        <span>
                          {candidate.unique_id ? `@${candidate.unique_id} · ` : ''}
                          {showsMergedTotal(candidate)
                            ? `${candidate.posts}/${mergedContentCount(candidate)}`
                            : candidate.posts}{' '}
                          {t('library.profile.stats.posts')}
                        </span>
                      </span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          </Modal>
        </>
      )}
    </div>
  )
}

function PostTile({
  row,
  href,
  aliasName,
  onOpen,
  onDelete,
}: {
  row: ArchivedRow
  href: string
  aliasName?: string | null
  onOpen: () => void
  onDelete?: () => void
}) {
  const { t } = useTranslation(['console', 'common'])
  const formatters = useFormatters()
  const [broken, setBroken] = useState(false)
  const cover = row.cover_url && !broken ? row.cover_url : null
  const caption = row.title || t('library.untitled')

  return (
    <div className={styles.tileWrap}>
      <a
        href={href}
        className={styles.tile}
        title={caption}
        onClick={(event) => {
          // Leave ctrl/cmd/middle clicks to the browser; plain clicks open the
          // drawer in place so the profile (and the Authors tab) stays put.
          if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0)
            return
          event.preventDefault()
          onOpen()
        }}
      >
        {cover ? (
          <img
            src={cover}
            alt=""
            loading="lazy"
            referrerPolicy="no-referrer"
            onError={() => {
              setBroken(true)
            }}
          />
        ) : (
          <span className={styles.tileEmpty}>{t('library.untitled')}</span>
        )}
        {aliasName ? (
          <span className={`${styles.tileChip} ${styles.tileAlias}`}>
            {t('library.profile.aliasChip', { name: aliasName })}
          </span>
        ) : null}
        {row.story ? (
          <span className={`${styles.tileChip} ${styles.tileStory}`}>
            {t('library.profile.storyBadge')}
          </span>
        ) : null}
        <span className={`${styles.tileChip} ${styles.tileDuration}`}>
          {row.duration_ms ? formatters.duration(row.duration_ms) : t('library.profile.albumBadge')}
        </span>
        <span className={styles.tileShade}>
          <span className={styles.tileTitle}>{caption}</span>
        </span>
      </a>
      {onDelete ? (
        <button
          type="button"
          className={styles.tileDelete}
          aria-label={t('library.profile.deletePost')}
          title={t('library.profile.deletePost')}
          onClick={(event) => {
            event.preventDefault()
            event.stopPropagation()
            onDelete()
          }}
        >
          ×
        </button>
      ) : null}
    </div>
  )
}

/** Compact number formatting for the profile's stats line. */
function mergedContentCount(author: {
  content_count: number | null
  content_count_total: number | null
}): number | null {
  return author.content_count_total ?? author.content_count
}

function showsMergedTotal(author: {
  posts: number
  content_count: number | null
  content_count_total: number | null
}): boolean {
  const total = mergedContentCount(author)
  return total !== null && total > author.posts
}

function compactCount(value: number | null): string {
  if (value === null) return '0'
  return new Intl.NumberFormat(undefined, {
    notation: 'compact',
    maximumFractionDigits: 1,
  }).format(value)
}
