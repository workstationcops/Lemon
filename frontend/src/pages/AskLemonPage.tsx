import {Suspense, lazy, useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {
  ChatComposer,
  ChatComposerInput,
  ChatLayout,
  ChatMessage,
  ChatMessageBubble,
  ChatMessageList,
  type ChatComposerInputHandle,
} from '@astryxdesign/core/Chat';
import {Icon} from '@astryxdesign/core/Icon';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutPanel,
  StackItem,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {ResizeHandle, useResizable} from '@astryxdesign/core/Resizable';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {Toolbar} from '@astryxdesign/core/Toolbar';
import {useToast} from '@astryxdesign/core/Toast';
import {AgentProcessTrace} from '../components/AgentProcessTrace';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {apiPost, triggerTextDownload} from '../lib/api';
import {formatInr, formatPctFromRate, getCurrentReturnPeriod} from '../lib/constants';
import type {
  AgentTraceStep,
  BrandProfile,
  HelperId,
  NavDestination,
} from '../lib/types';

const BrowserCopilotPanel = lazy(() =>
  import('../components/BrowserCopilotPanel').then((m) => ({
    default: m.BrowserCopilotPanel,
  })),
);

export interface AskTurn {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  traceSteps?: AgentTraceStep[];
  isStreaming?: boolean;
  cardType?: string;
  cardData?: Record<string, unknown>;
  caDetails?: string;
  followups?: string[];
}

interface AskLemonPageProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  activeReturnPeriod: string;
  onChangeReturnPeriod: (period: string) => void;
  turns: AskTurn[];
  isBusy: boolean;
  onAsk: (question: string) => void;
  onDropFiles: (files: File[]) => void;
  onClearLocalChat: () => void;
  onJumpToNav: (dest: NavDestination) => void;
  onOpenFiling: () => void;
  onOpenHelper: (helper: HelperId) => void;
}

export function AskLemonPage({
  profile,
  isSampleMode,
  activeReturnPeriod,
  turns,
  isBusy,
  onAsk,
  onDropFiles,
  onClearLocalChat,
  onJumpToNav,
  onOpenFiling,
  onOpenHelper,
}: AskLemonPageProps) {
  const showToast = useToast();
  const [artifactOpen, setArtifactOpen] = useState<'browser_copilot' | null>(null);
  const inputRef = useRef<ChatComposerInputHandle>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const turnEndRef = useRef<HTMLElement | null>(null);
  const panelResizable = useResizable({defaultSize: 400, minWidth: 320, maxWidth: 560});
  const lastTurn = turns.length > 0 ? turns[turns.length - 1] : undefined;
  const lastTurnId = lastTurn?.id ?? '';
  const lastTurnContentLength = lastTurn?.content.length ?? 0;
  const lastTurnStreaming = Boolean(lastTurn?.isStreaming);

  useEffect(() => {
    if (!lastTurnId) {
      return;
    }
    turnEndRef.current?.scrollIntoView({behavior: 'smooth', block: 'end'});
  }, [lastTurnId, lastTurnContentLength, lastTurnStreaming]);

  async function downloadCAPack(format: 'tally_xml' | 'zoho_csv' | 'gstr2b_csv' | 'gstr3b_json') {
    const activeGstin = isSampleMode
      ? profile.brand_gstin || '27AABCL1234C1Z4'
      : profile.brand_gstin.trim();
    if (!isSampleMode && !activeGstin && (format === 'gstr2b_csv' || format === 'gstr3b_json')) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Business Details first.',
        type: 'error',
        uniqueID: 'ca-gstin-err',
      });
      return;
    }
    const res = await apiPost<{filename?: string; content?: string; mime_type?: string; error?: string}>(
      '/api/v1/export/ca-pack',
      {
        export_format: format,
        use_workspace_books: true,
        company_name: profile.brand_name,
        brand_state: profile.brand_state,
        brand_gstin: activeGstin,
        return_period: activeReturnPeriod || getCurrentReturnPeriod(),
      },
    );
    if (!res.ok || !res.data.content) {
      showToast({
        body: res.error || 'Add and verify your bills first to export files for your CA.',
        type: 'error',
        uniqueID: 'ca-dl-err',
      });
      return;
    }
    triggerTextDownload(
      res.data.filename || `lemon_${format}.txt`,
      res.data.content,
      res.data.mime_type || 'text/plain',
    );
    showToast({
      body: `Downloaded ${res.data.filename || format}.`,
      type: 'info',
      uniqueID: 'ca-dl-ok',
    });
  }

  function renderTurnCard(turn: AskTurn) {
    const type = turn.cardType;
    const data = turn.cardData || {};
    if (!type) {
      return null;
    }

    if (type === 'price_check') {
      const cliff = Boolean(data.coupon_cliff);
      const dead = Boolean(data.dead_zone);
      return (
        <Card padding={4} variant="muted">
          <VStack gap={2}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={cliff || dead ? 'warning' : 'success'}
                label={cliff ? 'Discount trap' : dead ? 'Dead zone' : 'Clean'}
              />
              <Text weight="semibold">
                Final Price {formatInr(String(data.paid_amount ?? '0'))} · GST{' '}
                {String(data.gst_rate_pct ?? '5')}%
              </Text>
            </HStack>
            <Text type="supporting" color="secondary">
              MRP {formatInr(String(data.mrp ?? '0'))} · Tax included:{' '}
              {formatInr(String(data.total_tax ?? '0'))}
              {cliff ? ` · Potential over-collection: ${formatInr(String(data.over_tax_risk ?? '0'))}/unit` : ''}
            </Text>
            <HStack gap={2}>
              <Button
                label="Compare multiple products"
                variant="secondary"
                size="sm"
                onClick={() => onOpenHelper('price_check')}
              />
            </HStack>
          </VStack>
        </Card>
      );
    }

    if (type === 'rcm_check') {
      return (
        <Card padding={4} variant="muted">
          <VStack gap={2}>
            <HStack gap={2} vAlign="center">
              <StatusDot variant="success" label="Net zero tax" />
              <Text weight="semibold">
                ${String(data.usd_amount ?? '0')} USD ≈ {formatInr(String(data.inr_value ?? '0'))}
              </Text>
            </HStack>
            <Text type="supporting" color="secondary">
              Pay {formatInr(String(data.rcm_igst_18 ?? '0'))} tax and claim{' '}
              {formatInr(String(data.rcm_igst_18 ?? '0'))} right back. Net cost: ₹0.
            </Text>
          </VStack>
        </Card>
      );
    }

    if (type === 'hsn_lookup') {
      const entries = Array.isArray(data.entries)
        ? (data.entries as Array<{code: string; description: string; flat_rate: string; rate_rule: string}>)
        : [];
      return (
        <Card padding={3} variant="muted">
          <List density="compact" hasDividers>
            {entries.map((entry) => (
              <ListItem
                key={entry.code}
                label={entry.description}
                description={`HSN ${entry.code}`}
                endContent={
                  <Text weight="medium">
                    {entry.rate_rule === 'value_threshold_2500'
                      ? '5% / 18%'
                      : formatPctFromRate(entry.flat_rate)}
                  </Text>
                }
              />
            ))}
          </List>
        </Card>
      );
    }

    if (type === 'pending_approvals') {
      return (
        <HStack gap={2}>
          <Button
            label={`Open To-Do (${String(data.pending_count ?? '')})`}
            variant="primary"
            size="sm"
            onClick={() => onJumpToNav('todo')}
          />
        </HStack>
      );
    }

    if (type === 'ca_pack') {
      if (data.has_books === false) {
        return (
          <HStack gap={2} wrap="wrap">
            <Button
              label="Add your first bill"
              variant="primary"
              size="sm"
              onClick={() => fileRef.current?.click()}
            />
          </HStack>
        );
      }
      return (
        <HStack gap={2} wrap="wrap">
          <Button
            label="Download Tally XML"
            variant="primary"
            size="sm"
            onClick={() => void downloadCAPack('tally_xml')}
          />
          <Button
            label="Zoho Books CSV"
            variant="secondary"
            size="sm"
            onClick={() => void downloadCAPack('zoho_csv')}
          />
          <Button
            label="Portal Match CSV"
            variant="secondary"
            size="sm"
            onClick={() => void downloadCAPack('gstr2b_csv')}
          />
          <Button
            label="GSTR-3B Summary"
            variant="secondary"
            size="sm"
            onClick={() => void downloadCAPack('gstr3b_json')}
          />
        </HStack>
      );
    }

    if (type === 'launch_helper') {
      return (
        <HStack>
          <Button
            label="Open Brand Launch Helper"
            variant="primary"
            size="sm"
            onClick={() => onOpenHelper('launch')}
          />
        </HStack>
      );
    }

    if (type === 'filing_wizard') {
      return (
        <HStack>
          <Button
            label="Open Monthly Filing"
            variant="primary"
            size="sm"
            onClick={onOpenFiling}
          />
        </HStack>
      );
    }

    if (type === 'browser_copilot') {
      return (
        <HStack>
          <Button
            label="Open Website Guide"
            variant="primary"
            size="sm"
            onClick={() => setArtifactOpen('browser_copilot')}
          />
        </HStack>
      );
    }

    if (type === 'file_result') {
      const rawStatus = String(data.status ?? '');
      const safeEndState = String(data.safe_end_state ?? '');
      const titleText = String(data.title ?? '').trim();
      const messageText = String(data.message ?? '');
      const combined = `${titleText} ${messageText}`;
      const looksFailed =
        rawStatus === 'error' ||
        safeEndState === 'hard_integrity_block' ||
        /bill math is broken|could not read|failed|error/i.test(combined);
      const looksWarning =
        rawStatus === 'warning' ||
        safeEndState === 'needs_review' ||
        /needs attention|review|to-do|pending/i.test(combined);
      const variant: 'success' | 'warning' | 'error' = looksFailed
        ? 'error'
        : looksWarning
          ? 'warning'
          : 'success';
      const label =
        variant === 'error'
          ? 'Could not read file'
          : variant === 'warning'
            ? 'Bill needs attention'
            : titleText && !/^file checked$/i.test(titleText)
              ? titleText
              : 'File saved cleanly';
      return (
        <HStack gap={2} vAlign="center" wrap="wrap">
          <StatusDot variant={variant} label={label} />
          {messageText && variant !== 'success' && (
            <Text type="supporting" color="secondary">
              {messageText}
            </Text>
          )}
          <Button
            label="See in To-Do"
            variant="ghost"
            size="sm"
            onClick={() => onJumpToNav('todo')}
          />
        </HStack>
      );
    }

    if (type === 'gmail_sync_result') {
      const emailsScanned = Number(data.emails_scanned ?? 0);
      const imported = Number(data.imported_count ?? 0);
      const dupes = Number(data.duplicate_skipped_count ?? 0);
      const filteredOut = Number(data.filtered_out_count ?? 0);
      const needsReview = Number(data.needs_review_count ?? 0);
      const daysBack = Number(data.days_back ?? 30);
      const items = Array.isArray(data.items)
        ? (data.items as Array<{
            bill_id?: string;
            vendor_name?: string;
            invoice_no?: string;
            filename?: string;
            subject?: string;
            status?: string;
            total_amount?: string;
            plain_english_note?: string;
          }>)
        : [];
      return (
        <Card padding={4} variant="muted">
          <VStack gap={3}>
            <HStack gap={2} vAlign="center" wrap="wrap">
              <StatusDot
                variant={imported > 0 ? 'success' : dupes > 0 || filteredOut > 0 ? 'accent' : 'warning'}
                label={
                  imported > 0
                    ? `${imported} imported`
                    : dupes > 0
                      ? 'Already synced'
                      : filteredOut > 0
                        ? `${filteredOut} non-GST filtered`
                        : 'No bills found'
                }
              />
              <Text weight="semibold">
                Scanned {emailsScanned} email(s) · Last {daysBack} days
                {filteredOut > 0 ? ` · ${filteredOut} non-GST filtered` : ''}
              </Text>
            </HStack>

            {items.length > 0 && (
              <List density="compact" hasDividers>
                {items.slice(0, 10).map((item, idx) => (
                  <ListItem
                    key={`${item.bill_id || item.filename || 'att'}-${idx}`}
                    label={item.vendor_name || item.filename || item.subject || 'Invoice attachment'}
                    description={
                      item.status === 'imported'
                        ? `${item.invoice_no ? `${item.invoice_no} · ` : ''}${item.filename || ''}`
                        : item.plain_english_note || item.filename || ''
                    }
                    endContent={
                      item.total_amount && item.total_amount !== '0.00' ? (
                        <Text weight="medium">{formatInr(item.total_amount)}</Text>
                      ) : (
                        <Text type="supporting" color="secondary">
                          {item.status === 'skipped_duplicate'
                            ? 'Already saved'
                            : item.status === 'skipped_filtered'
                              ? 'Non-GST filtered'
                              : 'Skipped'}
                        </Text>
                      )
                    }
                  />
                ))}
              </List>
            )}

            <HStack gap={2} wrap="wrap">
              {needsReview > 0 && (
                <Button
                  label={`Review in To-Do (${needsReview})`}
                  variant="primary"
                  size="sm"
                  onClick={() => onJumpToNav('todo')}
                />
              )}
              {imported > 0 && (
                <Button
                  label="View in Money & Tax"
                  variant={needsReview > 0 ? 'secondary' : 'primary'}
                  size="sm"
                  onClick={() => onJumpToNav('money')}
                />
              )}
              {daysBack < 90 && (
                <Button
                  label="Search last 90 days"
                  variant="secondary"
                  size="sm"
                  onClick={() => onAsk('Fetch invoices from my Gmail from last 90 days')}
                />
              )}
              {daysBack >= 90 && daysBack < 365 && (
                <Button
                  label="Search last 1 year"
                  variant="secondary"
                  size="sm"
                  onClick={() => onAsk('Fetch invoices from my Gmail from last 365 days')}
                />
              )}
              <Button
                label="Manage inboxes"
                variant="ghost"
                size="sm"
                onClick={() => onJumpToNav('setup')}
              />
            </HStack>
          </VStack>
        </Card>
      );
    }

    if (type === 'gmail_connect') {
      const configured = Boolean(data.configured);
      const connected = Boolean(data.connected);
      const setupSteps = Array.isArray(data.setup_steps)
        ? (data.setup_steps as string[])
        : [];
      return (
        <Card padding={4} variant="muted">
          <VStack gap={3}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={connected ? 'success' : configured ? 'accent' : 'warning'}
                label={
                  connected ? 'Connected' : configured ? 'Ready to sign in' : 'Setup needed'
                }
              />
              <Text weight="semibold">
                {connected
                  ? 'Gmail inbox connected'
                  : configured
                    ? 'Ready for 1-click Google sign-in'
                    : 'Connect email bills in Setup (Local IMAP or 1-Click Google)'}
              </Text>
            </HStack>
            {setupSteps.length > 0 && (
              <List density="compact" hasDividers>
                {setupSteps.map((step, idx) => (
                  <ListItem key={idx} label={`Step ${idx + 1}`} description={step} />
                ))}
              </List>
            )}
            <HStack gap={2} wrap="wrap">
              {connected ? (
                <>
                  <Button
                    label="Pull Gmail bills now"
                    variant="primary"
                    size="sm"
                    onClick={() => onAsk('Fetch my invoices from Gmail')}
                  />
                  <Button
                    label="Manage inboxes in Setup"
                    variant="secondary"
                    size="sm"
                    onClick={() => onJumpToNav('setup')}
                  />
                </>
              ) : (
                <>
                  {!configured && (
                    <Button
                      label="Upload bills now"
                      variant="primary"
                      size="sm"
                      onClick={() => fileRef.current?.click()}
                    />
                  )}
                  <Button
                    label="Open Setup"
                    variant={configured ? 'primary' : 'secondary'}
                    size="sm"
                    onClick={() => onJumpToNav('setup')}
                  />
                </>
              )}
            </HStack>
          </VStack>
        </Card>
      );
    }

    if (type === 'empty_books_actions') {
      return (
        <HStack gap={2} wrap="wrap">
          <Button
            label="Upload a bill or CSV"
            variant="primary"
            size="sm"
            onClick={() => fileRef.current?.click()}
          />
          <Button
            label="Open Setup"
            variant="secondary"
            size="sm"
            onClick={() => onJumpToNav('setup')}
          />
        </HStack>
      );
    }

    return null;
  }

  return (
    <Layout
      height="fill"
      padding={0}
      content={
        <LayoutContent role="main" padding={0}>
          <HStack height="100%">
            <StackItem size="fill">
              <VStack height="100%">
                <Toolbar
                  label="Ask Lemon conversation actions"
                  dividers={['bottom']}
                  startContent={<Heading level={4}>Ask Lemon</Heading>}
                  endContent={
                    <HStack gap={2}>
                      <Button
                        label="Website Guide"
                        variant="ghost"
                        size="sm"
                        onClick={() =>
                          setArtifactOpen((prev) =>
                            prev === 'browser_copilot' ? null : 'browser_copilot',
                          )
                        }
                      />
                      <Button
                        label="New chat"
                        variant="ghost"
                        size="sm"
                        onClick={onClearLocalChat}
                      />
                    </HStack>
                  }
                />

                <StackItem size="fill" isScrollable>
                  <ChatLayout
                    density="spacious"
                    composer={
                      <ChatComposer
                        isDisabled={isBusy}
                        placeholder="Ask a follow-up, check a price, or drop a file…"
                        onSubmit={(val) => {
                          const txt = val.trim();
                          if (txt) {
                            onAsk(txt);
                          }
                        }}
                        input={
                          <ChatComposerInput
                            handleRef={inputRef}
                            placeholder="Ask a follow-up, check a price, or drop a file…"
                            onFiles={(files) => {
                              if (files.length > 0) {
                                onDropFiles(files);
                              }
                            }}
                          />
                        }
                        footerActions={
                          <Button
                            label="Add bill or file"
                            variant="ghost"
                            size="sm"
                            icon={<Icon icon="upload" size="sm" />}
                            onClick={() => fileRef.current?.click()}
                          />
                        }
                      />
                    }>
                    <ChatMessageList density="spacious" gap={4}>
                      {turns.map((turn) => (
                        <ChatMessage key={turn.id} sender={turn.role}>
                          <ChatMessageBubble
                            variant={turn.role === 'user' ? 'filled' : 'ghost'}>
                            <VStack gap={3}>
                              {turn.role === 'assistant' && (
                                <AgentProcessTrace
                                  steps={turn.traceSteps}
                                  isStreaming={Boolean(turn.isStreaming)}
                                />
                              )}
                              {turn.content && <Text>{turn.content}</Text>}
                              {turn.role === 'assistant' && renderTurnCard(turn)}
                              {turn.role === 'assistant' && turn.caDetails && (
                                <CADetailsDisclosure details={turn.caDetails} />
                              )}
                              {turn.role === 'assistant' &&
                                turn.followups &&
                                turn.followups.length > 0 && (
                                  <HStack gap={2} wrap="wrap">
                                    {turn.followups.map((q) => (
                                      <Button
                                        key={q}
                                        label={q}
                                        variant="secondary"
                                        size="sm"
                                        onClick={() => onAsk(q)}
                                      />
                                    ))}
                                  </HStack>
                                )}
                            </VStack>
                          </ChatMessageBubble>
                        </ChatMessage>
                      ))}
                      <VStack ref={turnEndRef} gap={0} />
                    </ChatMessageList>
                  </ChatLayout>
                </StackItem>
              </VStack>
            </StackItem>

            {artifactOpen === 'browser_copilot' && (
              <>
                <ResizeHandle
                  direction="horizontal"
                  hasDivider
                  resizable={panelResizable}
                  label="Resize website guide panel"
                />
                <LayoutPanel resizable={panelResizable} padding={4} isScrollable>
                  <VStack gap={3}>
                    <HStack hAlign="end">
                      <Button
                        label="Close panel"
                        variant="ghost"
                        size="sm"
                        onClick={() => setArtifactOpen(null)}
                      />
                    </HStack>
                    <Suspense fallback={<RouteLoader label="Loading Browser Co-Pilot…" />}>
                      <BrowserCopilotPanel profile={profile} />
                    </Suspense>
                  </VStack>
                </LayoutPanel>
              </>
            )}

            <input
              ref={fileRef}
              type="file"
              accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.json"
              hidden
              onChange={(e) => {
                const list = e.target.files ? Array.from(e.target.files) : [];
                if (list.length > 0) {
                  onDropFiles(list);
                }
                e.target.value = '';
              }}
            />
          </HStack>
        </LayoutContent>
      }
    />
  );
}
