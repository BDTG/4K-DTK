import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useSearchParams } from 'wouter'

import {
  Button,
  Card,
  EmptyState,
  ErrorState,
  Input,
  PageHeader,
  Skeleton,
} from '@/components'
import { useApiQuery } from '@/hooks'
import { patchParams } from '@/lib/contentLinks'
import { paths } from '@/lib/endpoints'

import styles from './Authors.module.css'

/**
 * The Library's landing view: one face per author, nothing else on the tile.
 *
 * The old wall of covers moved inside each author's profile page - the shape
 * both Douyin and Instagram use - so the question "whose posts do I have" is
 * answered at a glance instead of after reading captions. Only the avatar and
 * the nickname are drawn; a story in the archive lights the ring around the
 * face, the way the apps mark a profile with an active story.
 */

export interface ArchiveAuthorSummary {
  platform: string
  uid: string
  unique_id: string | null
  nickname: string
  avatar_url: string | null
  signature: string | null
  verified: boolean
  web_url: string | null
  follower_count: number | null
  following_count: number | null
  content_count: number | null
  content_count_total: number | null
  total_digg: number | null
  posts: number
  stories: number
  latest_post_at: string | null
  latest_story_at: string | null
  aliases: Array<{
    uid: string
    nickname: string
    unique_id: string | null
    avatar_url: string | null
  }>
  alias_of: { uid: string; nickname: string | null } | null
}

export interface AuthorsPage {
  items: ArchiveAuthorSummary[]
  cursor: string | null
  has_more: boolean
}

/** A profile can be taller than one page of sixty tiles. */
export const AUTHOR_PAGE_LIMIT = 60

/** The CDN serves the same face at several sizes by one path segment. */
export function avatarSrc(url: string | null, px: number): string | null {
  if (!url) return null
  return url.replace('/100x100/', `/${px}x${px}/`)
}

function initialOf(name: string): string {
  const first = Array.from(name.trim())[0] ?? '?'
  return first.toUpperCase()
}

export function VerifiedBadge({ className, label }: { className?: string; label: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" role="img" aria-label={label}>
      <title>{label}</title>
      <circle className={styles.badgeCircle} cx="12" cy="12" r="10" />
      <path
        className={styles.badgeCheck}
        d="M7.6 12.3l3 3 5.8-6.4"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

/**
 * One author's face, with a letter in the circle when the CDN image is absent
 * or refuses to load (avatar links are platform CDN links and can expire).
 */
export function AuthorAvatar({
  name,
  url,
  large = false,
  className,
}: {
  name: string
  url: string | null
  large?: boolean
  className?: string
}) {
  const [failed, setFailed] = useState(false)
  const src = failed ? null : avatarSrc(url, large ? 720 : 200)
  const classes = [styles.avatar, large ? styles.avatarLarge : '', className]
    .filter(Boolean)
    .join(' ')
  if (!src) {
    return (
      <span
        className={`${classes} ${styles.fallback}${large ? ` ${styles.fallbackLarge}` : ''}`}
        aria-hidden="true"
      >
        {initialOf(name)}
      </span>
    )
  }
  return (
    <img
      className={classes}
      src={src}
      alt=""
      loading="lazy"
      referrerPolicy="no-referrer"
      onError={() => {
        setFailed(true)
      }}
    />
  )
}

/** Authors (the default) or the old wall of posts, as a URL-backed switch. */
export function LibraryTabs({ mode }: { mode: 'authors' | 'posts' }) {
  const { t } = useTranslation('console')
  return (
    <div className={styles.tabs} role="tablist" aria-label={t('library.tabs.label')}>
      <Link
        href="/library"
        className={mode === 'authors' ? `${styles.tab} ${styles.tabActive}` : styles.tab}
        role="tab"
        aria-selected={mode === 'authors'}
      >
        {t('library.tabs.authors')}
      </Link>
      <Link
        href="/library?tab=posts"
        className={mode === 'posts' ? `${styles.tab} ${styles.tabActive}` : styles.tab}
        role="tab"
        aria-selected={mode === 'posts'}
      >
        {t('library.tabs.posts')}
      </Link>
    </div>
  )
}

/** Old links carry filter parameters; any of them means the posts view. */
const POST_PARAMS = [
  'platform',
  'content_id',
  'post',
  'author',
  'author_uid',
  'tag',
  'kind',
  'duration_bucket',
  'availability',
  'collection',
  'stored',
] as const

export function wantsPostsView(params: URLSearchParams): boolean {
  if (params.get('tab') === 'posts') return true
  return POST_PARAMS.some((name) => params.has(name))
}

export function LibraryAuthors() {
  const { t } = useTranslation(['console', 'common'])
  const [params, setParams] = useSearchParams()
  const appliedQ = params.get('q') ?? ''
  const [draft, setDraft] = useState(appliedQ)
  const [seenQ, setSeenQ] = useState(appliedQ)
  if (seenQ !== appliedQ) {
    setSeenQ(appliedQ)
    setDraft(appliedQ)
  }

  const query = useMemo(() => {
    const out: Record<string, string> = { limit: '200' }
    if (appliedQ) out['q'] = appliedQ
    return out
  }, [appliedQ])

  const authors = useApiQuery<AuthorsPage>({
    key: ['archive', 'authors', appliedQ],
    path: paths.archive.authors,
    params: query,
  })

  const items = authors.data?.items ?? []

  return (
    <div className="u-page">
      <PageHeader
        title={t('library.title')}
        description={t('library.authors.description')}
      />
      <LibraryTabs mode="authors" />

      <Card>
        <form
          className={styles.searchRow}
          onSubmit={(event) => {
            event.preventDefault()
            setParams((prev) => patchParams(prev, { q: draft.trim() || null }), { replace: true })
          }}
        >
          <Input
            value={draft}
            onChange={(event) => {
              setDraft(event.target.value)
            }}
            placeholder={t('library.authors.searchPlaceholder')}
            aria-label={t('library.authors.search')}
          />
          <Button type="submit" variant="primary">
            {t('library.authors.searchAction')}
          </Button>
        </form>
      </Card>

      {authors.isLoading ? (
        <div className={styles.directory}>
          {Array.from({ length: 12 }, (_, index) => (
            <div
              key={index}
              style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: '12px' }}
            >
              <Skeleton width={102} height={102} radius="50%" />
              <Skeleton width={84} height={12} />
            </div>
          ))}
        </div>
      ) : authors.error ? (
        <ErrorState
          error={authors.error}
          onRetry={() => {
            void authors.refetch()
          }}
        />
      ) : items.length === 0 ? (
        <Card>
          <EmptyState
            title={
              appliedQ ? t('library.authors.emptySearchTitle') : t('library.authors.emptyTitle')
            }
            description={
              appliedQ
                ? t('library.authors.emptySearchDescription')
                : t('library.authors.emptyDescription')
            }
          />
        </Card>
      ) : (
        <>
          <div className={styles.directory}>
            {items.map((author) => (
              <Link
                key={`${author.platform}:${author.uid}`}
                href={`/library/author/${encodeURIComponent(author.platform)}/${encodeURIComponent(author.uid)}`}
                className={styles.authorTile}
                title={author.nickname}
              >
                <span
                  className={
                    author.stories > 0 ? `${styles.ring} ${styles.ringStory}` : styles.ring
                  }
                >
                  <AuthorAvatar name={author.nickname} url={author.avatar_url} />
                  {author.verified ? (
                    <VerifiedBadge
                      className={styles.verified}
                      label={t('library.authors.verified')}
                    />
                  ) : null}
                </span>
                <span className={styles.authorText}>
                  <span className={styles.authorName}>{author.nickname}</span>
                  {author.alias_of ? (
                    <span className={styles.aliasNote}>
                      {t('library.profile.aliasOf', {
                        name: author.alias_of.nickname ?? author.alias_of.uid,
                      })}
                    </span>
                  ) : null}
                </span>
              </Link>
            ))}
          </div>
          {authors.data?.has_more ? (
            <p className={styles.moreHint}>{t('library.authors.moreHint')}</p>
          ) : null}
        </>
      )}
    </div>
  )
}
