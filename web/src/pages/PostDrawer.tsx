import { useTranslation } from 'react-i18next'

import { Button, Drawer, ErrorState, useToast } from '@/components'
import { useApiMutation, useApiQuery, useFormatters, useInvalidate } from '@/hooks'
import { apiPost } from '@/lib/api'
import { paths } from '@/lib/endpoints'

import { Detail, exportFile, type ArchivedRow } from './Library'

/**
 * One post's detail drawer, opened from somewhere other than the posts wall.
 *
 * The author profile reuses it so opening a tile keeps the author page (and
 * the Authors tab) underneath instead of jumping to the Library's posts view.
 * It reads the post from the list row already on screen when there is one, and
 * otherwise fetches the post by id, like a link into the Library does. Same
 * footer actions as the Library drawer: backfill the author, store the media
 * on this instance, export a stored video.
 */

const STORE_SETTLE_MS = 4000

export interface PostRef {
  platform: string
  content_id: string
}

export function PostDrawer({
  opened,
  listed,
  listLoading = false,
  onClose,
  onAuthor,
  onTag,
}: {
  opened: PostRef | null
  listed: ArchivedRow | null
  listLoading?: boolean
  onClose: () => void
  onAuthor: (uid: string) => void
  onTag: (tag: string) => void
}) {
  const { t } = useTranslation(['console', 'common'])
  const toast = useToast()
  const formatters = useFormatters()
  const invalidate = useInvalidate()

  const single = useApiQuery<ArchivedRow>({
    key: ['archive', 'post', opened?.platform, opened?.content_id],
    path: opened ? paths.archive.post(opened.platform, opened.content_id) : paths.archive.list,
    enabled: opened !== null && listed === null && !listLoading,
    retry: false,
  })
  const inspecting = opened ? (listed ?? single.data ?? null) : null

  const store = useApiMutation<{ download_id: string }, ArchivedRow>(
    (row) =>
      apiPost(
        paths.downloads.create,
        { platform: row.platform, content_id: row.content_id },
        { awaitTask: false },
      ),
    {
      onSuccess: () => {
        void invalidate(['downloads'])
        void invalidate(['archive'])
        window.setTimeout(() => {
          void invalidate(['archive'])
          void invalidate(['downloads'])
        }, STORE_SETTLE_MS)
        toast.success(t('library.toast.stored'))
      },
      onError: (error) => {
        toast.apiError(error, t('library.toast.storeFailed'))
      },
    },
  )

  const backfill = useApiMutation<{ task_id?: string }, ArchivedRow>(
    (row) =>
      apiPost(
        paths.archive.backfill,
        { platform: row.platform, author_id: row.author.uid },
        { awaitTask: false },
      ),
    {
      onSuccess: (_result, row) => {
        toast.success(t('library.toast.backfillStarted'), {
          description: row.author.nickname || row.author.uid,
        })
      },
      onError: (error) => {
        toast.apiError(error)
      },
    },
  )

  const exportableVideo =
    inspecting?.stored?.video != null
      ? paths.downloads.file(inspecting.stored.download_id, inspecting.stored.video)
      : null

  return (
    <Drawer
      open={opened !== null}
      onClose={onClose}
      title={inspecting ? inspecting.title || t('library.untitled') : (opened?.content_id ?? '')}
      description={opened ? `${opened.platform} · ${opened.content_id}` : undefined}
      footer={
        inspecting ? (
          <>
            <Button
              variant="secondary"
              loading={backfill.isPending}
              title={t('library.backfillHint')}
              onClick={() => {
                backfill.mutate(inspecting)
              }}
            >
              {t('library.backfill')}
            </Button>
            <Button
              variant={inspecting.stored ? 'secondary' : 'primary'}
              loading={store.isPending}
              title={
                inspecting.stored
                  ? t('library.storedHint', {
                      size: formatters.bytes(inspecting.stored.bytes_total),
                    })
                  : undefined
              }
              onClick={() => {
                store.mutate(inspecting)
              }}
            >
              {inspecting.stored ? t('library.storeAgain') : t('library.storeMedia')}
            </Button>
            {exportableVideo ? (
              <Button
                variant="primary"
                onClick={() => {
                  exportFile(exportableVideo)
                }}
              >
                {t('library.exportVideo')}
              </Button>
            ) : null}
          </>
        ) : undefined
      }
    >
      {inspecting ? (
        <Detail row={inspecting} onAuthor={onAuthor} onTag={onTag} />
      ) : single.error ? (
        <ErrorState error={single.error} compact />
      ) : (
        <p className="u-muted">{t('library.detail.loading')}</p>
      )}
    </Drawer>
  )
}
