import {Suspense, lazy, useEffect, useRef, useState, type ChangeEvent} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {DateInput} from '@astryxdesign/core/DateInput';
import type {ISODateString} from '@astryxdesign/core/utils';
import {
  ChatComposer,
  ChatComposerInput,
  ChatLayout,
  ChatMessage,
  ChatMessageBubble,
  ChatMessageList,
  type ChatComposerInputHandle,
} from '@astryxdesign/core/Chat';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {IconButton} from '@astryxdesign/core/IconButton';
import {
  HStack,
  Layout,
  LayoutContent,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {Markdown, type MarkdownComponents} from '@astryxdesign/core/Markdown';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {Toolbar} from '@astryxdesign/core/Toolbar';
import {useToast} from '@astryxdesign/core/Toast';
import {ArrowsPointingOutIcon} from '@heroicons/react/24/outline';
import {AgentProcessTrace} from '../components/AgentProcessTrace';
import {BrowserTaskCard} from '../components/BrowserTaskCard';
import {BROWSER_PLACEHOLDER, BrowserToggle} from '../components/BrowserToggle';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {GmailConnectCard} from '../components/GmailConnectCard';
import {LemonMark} from '../components/LemonMark';
import {RouteLoader} from '../components/RouteLoader';
import {StatusText} from '../components/StatusText';
import {downloadCaFile, type CaFileFormat} from '../lib/caFiles';
import {gmailOutcome} from '../lib/gmailItems';
import {defaultMailPeriodSelection} from '../lib/mailPeriods';
import {
  answerMarkdown,
  formatInr,
  formatMonth,
  formatPctFromRate,
  readableSentence,
} from '../lib/constants';
import {ACCEPTED_UPLOAD_EXTENSIONS} from '../lib/folderIntake';
import type {
  AgentTraceStep,
  BrandProfile,
  GmailAccountInfo,
  HelperId,
  NavDestination,
  SetupSection,
} from '../lib/types';

const ChatActionCards = lazy(() =>
  import('../components/ChatActionCards').then((m) => ({
    default: m.ChatActionCards,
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
  /** The question that made an action card, when the card itself was not kept. */
  askAgain?: string;
}

interface AskLemonPageProps {
  /** Shown beside another page instead of filling the window. */
  isPanel?: boolean;
  onClosePanel?: () => void;
  onOpenFullPage?: () => void;
  profile: BrandProfile;
  isSampleMode?: boolean;
  activeReturnPeriod: string;
  turns: AskTurn[];
  isBusy: boolean;
  onAsk: (question: string, isForBrowser?: boolean) => void;
  onDropFiles: (files: File[]) => void;
  onClearLocalChat: () => void;
  onMutated?: () => Promise<void>;
  onJumpToNav: (dest: NavDestination) => void;
  onOpenSetup: (section: SetupSection) => void;
  onOpenFiling: () => void;
  onOpenHelper: (helper: HelperId) => void;
}

/** Answers can come from AI, so links and pictures are shown as plain words only. */
const ANSWER_COMPONENTS: MarkdownComponents = {
  link: ({children}) => <>{children}</>,
  image: ({alt}) => <>{alt}</>,
};

export function AskLemonPage({
  isPanel = false,
  onClosePanel,
  onOpenFullPage,
  profile,
  isSampleMode = false,
  activeReturnPeriod,
  turns,
  isBusy,
  onAsk,
  onDropFiles,
  onClearLocalChat,
  onMutated,
  onJumpToNav,
  onOpenSetup,
  onOpenFiling,
  onOpenHelper,
}: AskLemonPageProps) {
  const showToast = useToast();
  const [isForBrowser, setIsForBrowser] = useState(false);
  const placeholder = isForBrowser ? BROWSER_PLACEHOLDER : 'Ask a question or drop a file…';
  const inputRef = useRef<ChatComposerInputHandle>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const folderRef = useRef<HTMLInputElement | null>(null);
  const turnEndRef = useRef<HTMLElement | null>(null);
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

  function handlePickedFiles(e: ChangeEvent<HTMLInputElement>) {
    const list = e.target.files ? Array.from(e.target.files) : [];
    e.target.value = '';
    if (list.length > 0) {
      onDropFiles(list);
    }
  }

  async function downloadCAPack(format: CaFileFormat) {
    showToast({...(await downloadCaFile(format, activeReturnPeriod)), uniqueID: 'ask-ca-file'});
  }

  function renderTurnCard(turn: AskTurn) {
    const type = turn.cardType;
    const data = turn.cardData || {};
    if (!type) {
      return null;
    }

    if (
      type === 'action_approve_bills' ||
      type === 'action_create_invoice' ||
      type === 'action_whatsapp_reminders'
    ) {
      return (
        <Suspense fallback={<RouteLoader label="Preparing action card…" />}>
          <ChatActionCards
            turnId={turn.id}
            cardType={type}
            cardData={data}
            profile={profile}
            isSampleMode={isSampleMode}
            onMutated={onMutated ?? (async () => {})}
            onJumpToNav={onJumpToNav}
          />
        </Suspense>
      );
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
            label="Supplier credit check (CSV)"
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

    if (type === 'browser_task') {
      const taskId = String(data.taskId ?? '');
      if (taskId) {
        return <BrowserTaskCard taskId={taskId} />;
      }
      return data.reason === 'ai_off' ? (
        <HStack>
          <Button label="Open Setup" variant="primary" size="sm" onClick={() => onOpenSetup('ai')} />
        </HStack>
      ) : null;
    }

    if (type === 'browser_copilot') {
      return (
        <HStack>
          <Button
            label="Open Website Guide"
            variant="primary"
            size="sm"
            onClick={() => onOpenHelper('portal_copilot')}
          />
        </HStack>
      );
    }

    if (type === 'file_result') {
      const variant =
        data.status === 'success' ? 'success' : data.status === 'warning' ? 'warning' : 'error';
      const isInTodo = data.is_in_todo === true;
      const label =
        variant === 'success' ? 'Saved' : isInTodo || variant === 'warning' ? 'Needs your check' : 'Not saved';
      return (
        <HStack gap={2} vAlign="center" wrap="wrap">
          <StatusDot variant={variant} label={label} />
          <Text type="supporting" color="secondary">
            {label}
          </Text>
          {isInTodo && (
            <Button
              label="See in To-Do"
              variant="ghost"
              size="sm"
              onClick={() => onJumpToNav('todo')}
            />
          )}
        </HStack>
      );
    }

    if (type === 'gmail_sync_result') {
      const emailsScanned = Number(data.emails_scanned ?? 0);
      const imported = Number(data.imported_count ?? 0);
      const dupes = Number(data.duplicate_skipped_count ?? 0);
      const filteredOut = Number(data.filtered_out_count ?? 0);
      const otherMonth = Number(data.other_month_count ?? 0);
      const salesFound = Number(data.sales_found_count ?? 0);
      const notRead = Number(data.not_read_count ?? 0);
      const needsReview = Number(data.needs_review_count ?? 0);
      const daysBack = Number(data.days_back ?? 30);
      const periodLabel = typeof data.period_label === 'string' ? data.period_label : '';
      const dateFrom = typeof data.date_from === 'string' ? data.date_from : '';
      const dateTo = typeof data.date_to === 'string' ? data.date_to : '';
      const invoiceKind = typeof data.invoice_kind === 'string' ? data.invoice_kind : 'purchase';
      const filingLabel =
        typeof data.filing_month_label === 'string' ? data.filing_month_label : '';
      const currentLabel =
        typeof data.current_month_label === 'string' ? data.current_month_label : '';
      const prevLabel = typeof data.prev_month_label === 'string' ? data.prev_month_label : '';
      const headerPeriod =
        periodLabel || (dateFrom && dateTo ? `${dateFrom} – ${dateTo}` : `last ${daysBack} days`);
      const extraNotes: string[] = [];
      if (otherMonth > 0) extraNotes.push(`${otherMonth} other date`);
      if (salesFound > 0) extraNotes.push(`${salesFound} sales found`);
      if (notRead > 0) extraNotes.push(`${notRead} not read yet`);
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
      const monthChips = [
        prevLabel && prevLabel !== headerPeriod ? prevLabel : '',
        filingLabel && filingLabel !== headerPeriod && !headerPeriod.startsWith(filingLabel)
          ? filingLabel
          : '',
        currentLabel && currentLabel !== headerPeriod ? currentLabel : '',
      ].filter(Boolean);
      return (
        <GmailSyncResultCard
          emailsScanned={emailsScanned}
          headerPeriod={headerPeriod}
          extraNotes={extraNotes}
          imported={imported}
          dupes={dupes}
          filteredOut={filteredOut}
          needsReview={needsReview}
          invoiceKind={invoiceKind}
          monthChips={monthChips}
          dateFromInitial={dateFrom}
          dateToInitial={dateTo}
          items={items}
          isBusy={isBusy}
          onAsk={onAsk}
          onJumpToNav={onJumpToNav}
          onManageInboxes={() => onOpenSetup('connections')}
        />
      );
    }

    if (type === 'gmail_connect') {
      const accounts = Array.isArray(data.accounts) ? (data.accounts as GmailAccountInfo[]) : [];
      return (
        <GmailConnectCard
          accounts={accounts}
          filingMonthLabel={
            typeof data.filing_month_label === 'string' ? data.filing_month_label : undefined
          }
          currentMonthLabel={
            typeof data.current_month_label === 'string' ? data.current_month_label : undefined
          }
          isBusy={isBusy}
          onAsk={onAsk}
          onOpenSetup={() => onOpenSetup('connections')}
        />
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
            onClick={() => onOpenSetup('connections')}
          />
        </HStack>
      );
    }

    return null;
  }

  const density = isPanel ? 'compact' : 'spacious';
  const suggestions = [
    `How much GST do I owe for ${formatMonth(activeReturnPeriod)}?`,
    'What needs my approval right now?',
    'Send clean files to my CA',
  ];

  return (
    <Layout
      height="fill"
      padding={0}
      content={
        <LayoutContent role={isPanel ? undefined : 'main'} padding={0} isScrollable={false}>
          <VStack height="100%">
            <Toolbar
              label="Ask Lemon conversation actions"
              dividers={['bottom']}
              startContent={<Heading level={4}>Ask Lemon</Heading>}
              endContent={
                <HStack gap={1} vAlign="center">
                  {turns.length > 0 && (
                    <Button label="New chat" variant="ghost" size="sm" onClick={onClearLocalChat} />
                  )}
                  {onOpenFullPage && (
                    <IconButton
                      label="Open as full page"
                      variant="ghost"
                      size="sm"
                      icon={<Icon icon={ArrowsPointingOutIcon} size="sm" />}
                      onClick={onOpenFullPage}
                    />
                  )}
                  {onClosePanel && (
                    <IconButton
                      label="Close Ask Lemon"
                      variant="ghost"
                      size="sm"
                      icon={<Icon icon="close" size="sm" />}
                      onClick={onClosePanel}
                    />
                  )}
                </HStack>
              }
            />

            {/* Scrolls by itself and keeps the question box at the bottom. */}
            <ChatLayout
              density={density}
              emptyState={
                <EmptyState
                  isCompact={isPanel}
                  icon={<LemonMark size={28} />}
                  title="Ask about your books"
                  description="Lemon answers from your saved bills, sales and returns."
                  actions={
                    <VStack gap={2} hAlign="center">
                      {suggestions.map((question) => (
                        <Button
                          key={question}
                          label={question}
                          variant="secondary"
                          size="sm"
                          isDisabled={isBusy}
                          onClick={() => onAsk(question)}
                        />
                      ))}
                    </VStack>
                  }
                />
              }
              composer={
                <ChatComposer
                  density={isPanel ? 'compact' : 'balanced'}
                  isDisabled={isBusy}
                  placeholder={placeholder}
                  onSubmit={(val) => {
                    const txt = val.trim();
                    if (txt) {
                      onAsk(txt, isForBrowser);
                      setIsForBrowser(false);
                    }
                  }}
                  input={
                    <ChatComposerInput
                      handleRef={inputRef}
                      placeholder={placeholder}
                      onFiles={(files) => {
                        if (files.length > 0) {
                          onDropFiles(files);
                        }
                      }}
                    />
                  }
                  footerActions={
                    <HStack gap={1} wrap="wrap">
                      <Button
                        label="Add bill or file"
                        variant="ghost"
                        size="sm"
                        icon={<Icon icon="upload" size="sm" />}
                        onClick={() => fileRef.current?.click()}
                      />
                      {!isPanel && (
                        <Button
                          label="Upload folder"
                          variant="ghost"
                          size="sm"
                          onClick={() => folderRef.current?.click()}
                        />
                      )}
                      <BrowserToggle isOn={isForBrowser} onChange={setIsForBrowser} />
                    </HStack>
                  }
                />
              }>
              {turns.length > 0 && (
                <ChatMessageList density={density} gap={4}>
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
                          {turn.content &&
                            (turn.role === 'assistant' ? (
                              <Markdown density="compact" components={ANSWER_COMPONENTS}>
                                {answerMarkdown(readableSentence(turn.content))}
                              </Markdown>
                            ) : (
                              <Text>{turn.content}</Text>
                            ))}
                          {turn.role === 'assistant' && renderTurnCard(turn)}
                          {turn.askAgain && (
                            <HStack>
                              <Button
                                label="Show the buttons again"
                                variant="secondary"
                                size="sm"
                                isDisabled={isBusy}
                                onClick={() => onAsk(turn.askAgain ?? '')}
                              />
                            </HStack>
                          )}
                          {turn.role === 'assistant' && turn.caDetails && (
                            <CADetailsDisclosure details={turn.caDetails} />
                          )}
                          {turn.role === 'assistant' &&
                            turn.followups &&
                            turn.followups.length > 0 && (
                              <HStack gap={2} wrap="wrap">
                                {turn.followups.slice(0, 3).map((q) => (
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
              )}
            </ChatLayout>

            <input
              ref={fileRef}
              type="file"
              multiple
              accept={ACCEPTED_UPLOAD_EXTENSIONS}
              hidden
              onChange={handlePickedFiles}
            />
            <input
              ref={(el) => {
                folderRef.current = el;
                el?.setAttribute('webkitdirectory', '');
                el?.setAttribute('directory', '');
              }}
              type="file"
              multiple
              hidden
              onChange={handlePickedFiles}
            />
          </VStack>
        </LayoutContent>
      }
    />
  );
}

interface GmailSyncResultItem {
  bill_id?: string;
  vendor_name?: string;
  invoice_no?: string;
  filename?: string;
  subject?: string;
  status?: string;
  total_amount?: string;
  plain_english_note?: string;
}

interface GmailSyncResultCardProps {
  emailsScanned: number;
  headerPeriod: string;
  extraNotes: string[];
  imported: number;
  dupes: number;
  filteredOut: number;
  needsReview: number;
  invoiceKind: string;
  monthChips: string[];
  dateFromInitial: string;
  dateToInitial: string;
  items: GmailSyncResultItem[];
  isBusy: boolean;
  onAsk: (question: string) => void;
  onJumpToNav: (dest: NavDestination) => void;
  onManageInboxes: () => void;
}

function GmailSyncResultCard({
  emailsScanned,
  headerPeriod,
  extraNotes,
  imported,
  dupes,
  filteredOut,
  needsReview,
  invoiceKind,
  monthChips,
  dateFromInitial,
  dateToInitial,
  items,
  isBusy,
  onAsk,
  onJumpToNav,
  onManageInboxes,
}: GmailSyncResultCardProps) {
  const defaults = defaultMailPeriodSelection();
  const [pickingDates, setPickingDates] = useState(false);
  const [dateFrom, setDateFrom] = useState(dateFromInitial || defaults.dateFrom);
  const [dateTo, setDateTo] = useState(dateToInitial || defaults.dateTo);
  const [dateError, setDateError] = useState('');

  function submitRange() {
    if (!dateFrom || !dateTo) {
      setDateError('Pick both a start date and an end date.');
      return;
    }
    if (dateFrom > dateTo) {
      setDateError('The start date must be on or before the end date.');
      return;
    }
    setDateError('');
    setPickingDates(false);
    onAsk(`Fetch bills from Gmail from ${dateFrom} to ${dateTo}`);
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack gap={2} vAlign="center" wrap="wrap">
          <StatusDot
            variant={
              imported > 0 ? 'success' : dupes > 0 || filteredOut > 0 ? 'accent' : 'warning'
            }
            label={
              imported > 0
                ? `${imported} added`
                : dupes > 0
                  ? 'Already saved'
                  : filteredOut > 0
                    ? `${filteredOut} left out`
                    : 'No bills found'
            }
          />
          <Text weight="semibold">
            {emailsScanned === 1 ? '1 email' : `${emailsScanned} emails`} checked, {headerPeriod}
          </Text>
          {extraNotes.length > 0 && (
            <Text type="supporting" color="secondary">
              {extraNotes.join(' · ')}
            </Text>
          )}
        </HStack>

        {items.length > 0 && (
          <List density="compact" hasDividers>
            {items.slice(0, 20).map((item, idx) => (
              <ListItem
                key={`${item.bill_id || item.filename || 'att'}-${idx}`}
                label={item.vendor_name || item.filename || item.subject || 'Invoice attachment'}
                description={
                  item.status === 'imported'
                    ? `${item.invoice_no ? `${item.invoice_no} · ` : ''}${item.filename || ''}`
                    : item.plain_english_note || item.filename || ''
                }
                endContent={
                  item.status === 'imported' ? (
                    <Text weight="medium">{formatInr(item.total_amount)}</Text>
                  ) : (
                    <Text type="supporting" color="secondary">
                      {gmailOutcome(item.status)}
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
          {monthChips.slice(0, 2).map((label) => (
            <Button
              key={label}
              label={`Fetch ${label}`}
              variant="secondary"
              size="sm"
              isDisabled={isBusy}
              onClick={() => onAsk(`Fetch ${label} GST bills from Gmail`)}
            />
          ))}
          <Button
            label="This quarter"
            variant="secondary"
            size="sm"
            isDisabled={isBusy}
            onClick={() => onAsk("Fetch this quarter's bills from Gmail")}
          />
          <Button
            label={pickingDates ? 'Hide dates' : 'Pick dates'}
            variant="ghost"
            size="sm"
            isDisabled={isBusy}
            onClick={() => {
              setDateError('');
              setPickingDates((prev) => !prev);
            }}
          />
          {invoiceKind === 'purchase' && (
            <Button
              label="Include sales invoices"
              variant="ghost"
              size="sm"
              isDisabled={isBusy}
              onClick={() =>
                onAsk(`Fetch sales and purchase invoices from Gmail for ${headerPeriod}`)
              }
            />
          )}
          <Button
            label="Manage inboxes"
            variant="ghost"
            size="sm"
            onClick={onManageInboxes}
          />
        </HStack>

        {pickingDates && (
          <VStack gap={1.5}>
            <HStack gap={2} vAlign="end" wrap="wrap">
              <DateInput
                label="From"
                value={(dateFrom || undefined) as ISODateString | undefined}
                onChange={(v) => {
                  setDateError('');
                  setDateFrom(v ?? '');
                }}
              />
              <DateInput
                label="To"
                value={(dateTo || undefined) as ISODateString | undefined}
                onChange={(v) => {
                  setDateError('');
                  setDateTo(v ?? '');
                }}
              />
              <Button
                label="Fetch range"
                variant="primary"
                size="sm"
                isDisabled={isBusy}
                onClick={submitRange}
              />
            </HStack>
            {dateError && <StatusText variant="warning" label={dateError} />}
          </VStack>
        )}
      </VStack>
    </Card>
  );
}
