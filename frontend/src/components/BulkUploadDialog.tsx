import {useRef} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {List, ListItem} from '@astryxdesign/core/List';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {HStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import type {BulkUploadSummary} from '../lib/bulkUpload';
import {ACCEPTED_UPLOAD_EXTENSIONS} from '../lib/folderIntake';
import type {BulkUploadStatus} from '../lib/types';
import {AppDialog} from './AppDialog';

interface BulkUploadDialogProps {
  isOpen: boolean;
  isRunning: boolean;
  summary: BulkUploadSummary | null;
  onAddMoreFiles: (files: File[]) => void;
  onOpenTodo: () => void;
  onOpenMoney: () => void;
  onClose: () => void;
}

function statusVariant(
  status: BulkUploadStatus,
): 'success' | 'warning' | 'error' | 'accent' | 'neutral' {
  if (status === 'success') return 'success';
  if (status === 'warning') return 'warning';
  if (status === 'error') return 'error';
  if (status === 'working') return 'accent';
  return 'neutral';
}

function statusLabel(status: BulkUploadStatus): string {
  if (status === 'success') return 'Done';
  if (status === 'warning') return 'Check';
  if (status === 'error') return 'Failed';
  if (status === 'working') return 'Working';
  return 'Waiting';
}

export function BulkUploadDialog({
  isOpen,
  isRunning,
  summary,
  onAddMoreFiles,
  onOpenTodo,
  onOpenMoney,
  onClose,
}: BulkUploadDialogProps) {
  const filesInputRef = useRef<HTMLInputElement | null>(null);
  const folderInputRef = useRef<HTMLInputElement | null>(null);

  const items = summary?.items ?? [];
  const total = summary?.totalCount ?? 0;
  const completed = items.filter(
    (it) => it.status === 'success' || it.status === 'warning' || it.status === 'error',
  ).length;
  const successCount = summary?.successCount ?? 0;
  const warningCount = summary?.warningCount ?? 0;
  const errorCount = summary?.errorCount ?? 0;
  const todoCount = summary?.todoCount ?? 0;

  return (
    <AppDialog
      title={isRunning ? 'Sorting & reading your files…' : 'Finished reading your files'}
      subtitle={
        isRunning
          ? 'Lemon reads bills first, then matches sales, bank statements, and GST credits automatically.'
          : `${successCount} done · ${warningCount} to check · ${errorCount} not added`
      }
      isOpen={isOpen}
      onClose={() => {
        if (!isRunning) {
          onClose();
        }
      }}
      width={620}
      footer={
        <HStack hAlign="between" vAlign="center" gap={2} wrap="wrap">
          <HStack gap={2} wrap="wrap">
            {!isRunning && (
              <>
                <Button
                  label="Add more files"
                  variant="ghost"
                  size="sm"
                  onClick={() => filesInputRef.current?.click()}
                />
                <Button
                  label="Choose folder"
                  variant="ghost"
                  size="sm"
                  onClick={() => folderInputRef.current?.click()}
                />
              </>
            )}
          </HStack>
          <HStack gap={2} wrap="wrap">
            {!isRunning && todoCount > 0 && (
              <Button
                label={`Open To-Do (${todoCount})`}
                variant="primary"
                size="sm"
                onClick={() => {
                  onClose();
                  onOpenTodo();
                }}
              />
            )}
            {!isRunning && (
              <Button
                label="View Money & Tax"
                variant={todoCount > 0 ? 'secondary' : 'primary'}
                size="sm"
                onClick={() => {
                  onClose();
                  onOpenMoney();
                }}
              />
            )}
            <Button
              label={isRunning ? 'Working…' : 'Done'}
              variant="secondary"
              size="sm"
              isDisabled={isRunning}
              onClick={onClose}
            />
          </HStack>
        </HStack>
      }>
      <ProgressBar
        label="Upload progress"
        value={completed}
        max={Math.max(1, total)}
        hasValueLabel
        variant={
          !isRunning && errorCount > 0 && successCount === 0
            ? 'error'
            : !isRunning && warningCount > 0
              ? 'warning'
              : 'accent'
        }
        formatValueLabel={() => `${completed} of ${total} files`}
      />

      {!isRunning && total > 0 && (
        <Banner
          status={
            errorCount > 0 && successCount === 0
              ? 'error'
              : warningCount > 0 || errorCount > 0
                ? 'warning'
                : 'success'
          }
          collapsible={false}
          title={
            errorCount > 0
              ? `${errorCount} file${errorCount === 1 ? ' was' : 's were'} not added`
              : todoCount > 0
                ? `${todoCount} file${todoCount === 1 ? '' : 's'} waiting in To-Do`
                : warningCount > 0
                  ? `${warningCount} file${warningCount === 1 ? ' needs' : 's need'} a look`
                  : 'Every file is saved'
          }
          description={
            errorCount > 0
              ? `The reason is next to each file below.${todoCount > 0 ? ` ${todoCount} more ${todoCount === 1 ? 'waits' : 'wait'} in To-Do.` : ''}`
              : todoCount > 0
                ? 'The rest is already in your books. Open To-Do to answer the open questions.'
                : warningCount > 0
                  ? 'See the note next to each file below.'
                  : 'Your books and summaries are up to date.'
          }
        />
      )}

      <List density="compact" hasDividers edge="flush">
        {items.map((item) => (
          <ListItem
            key={item.id}
            startContent={
              <StatusDot variant={statusVariant(item.status)} label={statusLabel(item.status)} />
            }
            label={
              <HStack gap={2} vAlign="center" wrap="wrap">
                <Text weight="medium">{item.filename}</Text>
                <Badge label={item.category} variant="neutral" />
              </HStack>
            }
            description={
              <Text type="supporting" color="secondary">
                {item.sheetNote ? `${item.sheetNote} · ${item.summary}` : item.summary}
              </Text>
            }
          />
        ))}
      </List>

      <input
        ref={filesInputRef}
        type="file"
        multiple
        accept={ACCEPTED_UPLOAD_EXTENSIONS}
        hidden
        onChange={(e) => {
          const list = e.target.files ? Array.from(e.target.files) : [];
          e.target.value = '';
          if (list.length > 0) {
            onAddMoreFiles(list);
          }
        }}
      />
      <input
        ref={(el) => {
          folderInputRef.current = el;
          if (el) {
            el.setAttribute('webkitdirectory', '');
            el.setAttribute('directory', '');
          }
        }}
        type="file"
        multiple
        hidden
        onChange={(e) => {
          const list = e.target.files ? Array.from(e.target.files) : [];
          e.target.value = '';
          if (list.length > 0) {
            onAddMoreFiles(list);
          }
        }}
      />
    </AppDialog>
  );
}
