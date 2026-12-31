import { type FormEvent, useState } from 'react'
import { useTranslation } from 'react-i18next'

import {
  AuthorAvatar,
} from './LibraryAuthors'
import styles from './Search.module.css'

import { Button, EmptyState, ErrorState, Input, PageHeader, Skeleton, useToast } from '@/components'
import { useFormatters } from '@/hooks'
import { apiGet, apiPost } from '@/lib/api'
import { paths } from '@/lib/endpoints'

const PLATFORM = 'douyin'

type Mode = 'posts' | 'authors'

interface SearchPage<T> {
  items: T[]
  cursor: string | null
  has_more: boolean
}

interface SearchAuthorStats {
  follower_count?: number | null
  total_digg?: number | null
  content_count?: number | null
}

interface SearchAuthor {
  platform?: string
  uid: string
  nickname: string
  unique_id?: string | null
  avatar?: { url?: string | null; urls?: string[] } | null
  avatar_url?: string | null
  signature?: string | null
  web_url?: string | null
  verified?: boolean
  stats?: SearchAuthorStats | null
  follower_count?: number | null
}

interface SearchPostAuthor {
  uid?: string
  nickname?: string
}

interface SearchPost {
  platform?: string
  content_id: string
  kind?: string
  title?: string
  description?: string
  created_at?: string | null
  duration_ms?: number | null
  web_url?: string | null
  author?: SearchPostAuthor | null
  media?: { covers?: Array<{ url?: string | null; urls?: string[] }> } | null
  stats?: { play_count?: number | null; digg_count?: number | null } | null
}

function authorAvatarUrl(author: SearchAuthor): string | null {
  const direct = author.avatar_url ?? author.avatar?.url ?? author.avatar?.urls?.[0]
  return direct && direct.trim() ? direct : null
}

function authorFollowers(author: SearchAuthor): number | null {
  return author.follower_count ?? author.stats?.follower_count ?? null
}

function postCoverUrl(post: SearchPost): string | null {
  const cover = post.media?.covers?.[0]
  const direct = cover?.url ?? cover?.urls?.[0]
  return direct && direct.trim() ? direct : null
}

export default function SearchPage() {
  const { t } = useTranslation('console')
  const fmt = useFormatters()
  const toast = useToast()

  const [keyword, setKeyword] = useState('')
  const [mode, setMode] = useState<Mode>('posts')
  const [active, setActive] = useState<{ keyword: string; mode: Mode } | null>(null)
  const [posts, setPosts] = useState<SearchPost[]>([])
  const [authors, setAuthors] = useState<SearchAuthor[]>([])
  const [cursor, setCursor] = useState<string | null>(null)
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [downloading, setDownloading] = useState<string | null>(null)

  async function search(nextMode: Mode, rawKeyword: string, append: boolean) {
    const text = rawKeyword.trim()
    if (!text || (!append && loading)) return
    if (!append) {
      setLoading(true)
      setError(null)
      setActive({ keyword: text, mode: nextMode })
      setPosts([])
      setAuthors([])
      setCursor(null)
      setHasMore(false)
    } else {
      if (loadingMore || !cursor) return
      setLoadingMore(true)
    }
    try {
      const params: Record<string, string | number> = {
        keyword: text,
        count: 20,
        wait: 30,
      }
      if (append && cursor) params.cursor = cursor
      if (nextMode === 'posts') {
        const page = await apiGet<SearchPage<SearchPost>>(paths.search.posts(PLATFORM), { params })
        setPosts((prev) => (append ? [...prev, ...page.items] : page.items))
        setCursor(page.cursor)
        setHasMore(Boolean(page.has_more && page.cursor))
      } else {
        const page = await apiGet<SearchPage<SearchAuthor>>(paths.search.users(PLATFORM), {
          params,
        })
        setAuthors((prev) => (append ? [...prev, ...page.items] : page.items))
        setCursor(page.cursor)
        setHasMore(Boolean(page.has_more && page.cursor))
      }
    } catch (caught) {
      setError(caught)
    } finally {
      setLoading(false)
      setLoadingMore(false)
    }
  }

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    void search(mode, keyword, false)
  }

  function selectMode(next: Mode) {
    setMode(next)
    if (active) void search(next, active.keyword, false)
  }

  async function download(post: SearchPost) {
    if (downloading) return
    setDownloading(post.content_id)
    try {
      await apiPost(
        paths.downloads.create,
        { platform: post.platform ?? PLATFORM, content_id: post.content_id, skip_existing: true },
        { awaitTask: false },
      )
      toast.success(t('search.downloadQueued'), {
        description: post.title || post.description || post.content_id,
      })
    } catch (caught) {
      toast.apiError(caught, t('search.downloadFailed'))
    } finally {
      setDownloading(null)
    }
  }

  const currentEmpty =
    active &&
    (active.mode === 'posts' ? posts.length === 0 : authors.length === 0)

  return (
    <>
      <PageHeader title={t('search.title')} description={t('search.description')} />

      <form className={styles.controls} onSubmit={onSubmit}>
        <Input
          value={keyword}
          onChange={(event) => {
            setKeyword(event.target.value)
          }}
          label={t('search.keywordLabel')}
          placeholder={t('search.placeholder')}
          autoFocus
        />
        <div className={styles.actions}>
          <Button
            type="submit"
            variant="primary"
            loading={loading}
            disabled={!keyword.trim()}
          >
            {t('search.action')}
          </Button>
        </div>
      </form>

      <div className={styles.modes} role="tablist" aria-label={t('search.title')}>
        <button
          type="button"
          role="tab"
          aria-selected={mode === 'posts'}
          className={`${styles.mode}${mode === 'posts' ? ` ${styles.modeActive}` : ''}`}
          onClick={() => {
            selectMode('posts')
          }}
        >
          {t('search.modePosts')}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={mode === 'authors'}
          className={`${styles.mode}${mode === 'authors' ? ` ${styles.modeActive}` : ''}`}
          onClick={() => {
            selectMode('authors')
          }}
        >
          {t('search.modeAuthors')}
        </button>
      </div>

      <p className={styles.note}>{t('search.note')}</p>

      {loading ? (
        <div className={styles.grid} aria-busy="true">
          {Array.from({ length: 6 }, (_, index) => (
            <Skeleton key={index} height={220} radius="var(--radius-lg)" />
          ))}
        </div>
      ) : error ? (
        <ErrorState
          error={error}
          onRetry={() => {
            if (active) void search(active.mode, active.keyword, false)
          }}
        />
      ) : !active ? (
        <EmptyState
          title={t('search.startTitle')}
          description={t('search.startDescription')}
        />
      ) : currentEmpty ? (
        <EmptyState
          title={t('search.emptyTitle')}
          description={t('search.emptyDescription')}
        />
      ) : active.mode === 'authors' ? (
        <>
          <div className={styles.authorGrid}>
            {authors.map((author) => (
              <a
                key={author.uid}
                className={styles.authorCard}
                href={author.web_url ?? '#'}
                target="_blank"
                rel="noreferrer"
              >
                <AuthorAvatar name={author.nickname} url={authorAvatarUrl(author)} />
                <div className={styles.authorBody}>
                  <strong className={styles.authorName}>{author.nickname}</strong>
                  {author.unique_id ? (
                    <span className={styles.authorHandle}>@{author.unique_id}</span>
                  ) : null}
                  {authorFollowers(author) !== null ? (
                    <span className={styles.authorFollowers}>
                      {t('search.followers', {
                        count: fmt.compact(authorFollowers(author)),
                      })}
                    </span>
                  ) : null}
                  {author.signature ? (
                    <span className={styles.authorSignature}>{author.signature}</span>
                  ) : null}
                </div>
              </a>
            ))}
          </div>
          {hasMore ? (
            <div className={styles.more}>
              <Button
                loading={loadingMore}
                onClick={() => {
                  if (active) void search(active.mode, active.keyword, true)
                }}
              >
                {t('search.more')}
              </Button>
            </div>
          ) : null}
        </>
      ) : (
        <>
          <div className={styles.videoGrid}>
            {posts.map((post) => {
              const cover = postCoverUrl(post)
              const duration =
                post.duration_ms != null ? fmt.duration(post.duration_ms) : null
              const title = post.title || post.description || t('search.noTitle')
              return (
                <article className={styles.videoCard} key={post.content_id}>
                  <a
                    className={styles.videoLink}
                    href={post.web_url ?? '#'}
                    target="_blank"
                    rel="noreferrer"
                  >
                    <div className={styles.thumb}>
                      {cover ? (
                        <img src={cover} alt="" loading="lazy" referrerPolicy="no-referrer" />
                      ) : (
                        <span className={styles.thumbFallback}>{title.slice(0, 24)}</span>
                      )}
                      {duration ? <span className={styles.duration}>{duration}</span> : null}
                    </div>
                    <span className={styles.videoTitle}>{title}</span>
                    <span className={styles.videoMeta}>
                      {[post.author?.nickname, post.created_at ? fmt.date(post.created_at) : null]
                        .filter(Boolean)
                        .join(' · ')}
                    </span>
                  </a>
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={downloading === post.content_id}
                    onClick={() => {
                      void download(post)
                    }}
                  >
                    {t('search.download')}
                  </Button>
                </article>
              )
            })}
          </div>
          {hasMore ? (
            <div className={styles.more}>
              <Button
                loading={loadingMore}
                onClick={() => {
                  if (active) void search(active.mode, active.keyword, true)
                }}
              >
                {t('search.more')}
              </Button>
            </div>
          ) : null}
        </>
      )}
    </>
  )
}
