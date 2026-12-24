import {Suspense, lazy, useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {ClickableCard} from '@astryxdesign/core/ClickableCard';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Grid} from '@astryxdesign/core/Grid';
import {Icon} from '@astryxdesign/core/Icon';
import {HStack, Layout, LayoutContent, VStack} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {Heading, Text} from '@astryxdesign/core/Text';
import {ChatBubbleLeftRightIcon, ChevronRightIcon} from '@heroicons/react/24/outline';
import {LemonMark} from '../components/LemonMark';
import {RouteLoader} from '../components/RouteLoader';
import {getMonthlyDashboard} from '../lib/api';
import {formatDay, formatInr, formatMonth, plainText} from '../lib/constants';
import {ACCEPTED_UPLOAD_EXTENSIONS} from '../lib/folderIntake';
import type {
  FounderInboxResponse,
  MonthlyCashMetricPoint,
  MonthlyCloseStep,
  MonthlyDashboardResponse,
  WorkspaceStateResponse,
} from '../lib/types';

const MonthlyCloseBar = lazy(() =>
  import('../components/MonthlyCloseBar').then((m) => ({default: m.MonthlyCloseBar})),
);

const SHOWN_ITEMS = 3;

interface HomePageProps {
  inbox: FounderInboxResponse;
  workspace: WorkspaceStateResponse;
  activeReturnPeriod: string;
  isChatOpen: boolean;
  onOpenTodo: (itemId?: string) => void;
  /** The month's GST return, at one of its three steps. */
  onOpenFiling: (step: number) => void;
  onOpenMoney: () => void;
  onOpenConnections: () => void;
  onOpenChat: () => void;
  onSelectCloseStep: (step: MonthlyCloseStep) => void;
  onDropFiles: (files: File[]) => void;
}

function dueSentence(dashboard: MonthlyDashboardResponse, month: string): string {
  const day = formatDay(dashboard.gst_due_date);
  const left = dashboard.gst_days_left;
  if (!day || left === null || left === undefined) {
    return '';
  }
  if (left < 0) {
    return `GST for ${month} was due on ${day}.`;
  }
  if (left === 0) {
    return `GST for ${month} is due today.`;
  }
  return `GST for ${month} is due on ${day}, in ${left} ${left === 1 ? 'day' : 'days'}.`;
}

function hasMoney(amount: string | undefined): amount is string {
  return Boolean(amount) && Number(amount) > 0;
}

function creditNote(metrics: MonthlyCashMetricPoint): string {
  if (!metrics.has_gstr2b) {
    return 'Add your GST credit file (GSTR-2B) to check';
  }
  if (metrics.credit_at_risk_inr === undefined) {
    // The screens are newer than the Lemon that is still running.
    return 'Quit Lemon and open it again to see this';
  }
  if (!hasMoney(metrics.credit_at_risk_inr)) {
    return 'Nothing is on hold';
  }
  if (!hasMoney(metrics.credit_with_suppliers_inr)) {
    return 'You can claim it once these bills are checked';
  }
  return Number(metrics.credit_with_suppliers_inr) >= Number(metrics.credit_at_risk_inr)
    ? 'Your suppliers have not reported these bills yet'
    : `${formatInr(metrics.credit_with_suppliers_inr)} waits for a supplier, the rest for a check`;
}

interface MoneyCard {
  key: string;
  label: string;
  value: string;
  note: string;
  onClick: () => void;
}

export function HomePage({
  inbox,
  workspace,
  activeReturnPeriod,
  isChatOpen,
  onOpenTodo,
  onOpenFiling,
  onOpenMoney,
  onOpenConnections,
  onOpenChat,
  onSelectCloseStep,
  onDropFiles,
}: HomePageProps) {
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [dashboard, setDashboard] = useState<MonthlyDashboardResponse | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    let cancelled = false;
    void getMonthlyDashboard(activeReturnPeriod, workspace.active_company_id || undefined).then(
      (res) => {
        if (cancelled) {
          return;
        }
        if (res.ok) {
          setDashboard(res.data);
        }
        setError(res.ok ? '' : res.data?.error || res.error || 'Could not load this month.');
      },
    );
    return () => {
      cancelled = true;
    };
  }, [activeReturnPeriod, workspace]);

  const month = formatMonth(activeReturnPeriod);
  const shown = dashboard?.active_return_period === activeReturnPeriod ? dashboard : null;
  const pending = inbox.snapshot.pending_count;
  const toCheck = inbox.items.filter((item) => item.category !== 'deadline');
  const nextItems = toCheck.slice(0, SHOWN_ITEMS);
  const hasBooks =
    workspace.total_bills > 0 || (workspace.available_return_periods ?? []).length > 0;

  function moneyCards(metrics: MonthlyCashMetricPoint): MoneyCard[] {
    const isGstKnown = metrics.has_sales_data || hasMoney(metrics.cash_gst_due_inr);
    const isCodKnown = metrics.has_sales_data || hasMoney(metrics.stuck_cod_inr);
    let gstNote = 'Add the sales of this month to see it';
    if (hasMoney(metrics.cash_gst_waiting_inr)) {
      gstNote = `Plus ${formatInr(metrics.cash_gst_waiting_inr)} once you confirm the bills waiting in To-Do`;
    } else if (isGstKnown) {
      gstNote =
        metrics.safe_end_state === 'auto_verified'
          ? 'After your GST credit'
          : 'Can still change, some entries need a check';
    }
    return [
      {
        key: 'gst',
        label: 'GST to pay',
        value: isGstKnown ? formatInr(metrics.cash_gst_due_inr) : 'Not known yet',
        note: gstNote,
        onClick: () => (isGstKnown ? onOpenFiling(2) : onOpenMoney()),
      },
      {
        key: 'cod',
        label: 'Cash stuck with couriers',
        // Without the month's sales, zero would be a guess.
        value: isCodKnown ? formatInr(metrics.stuck_cod_inr) : 'Not known yet',
        note: !isCodKnown
          ? 'Add the sales of this month to see it'
          : hasMoney(metrics.stuck_cod_inr)
            ? 'Cash on delivery not paid to you yet'
            : 'No cash on delivery is waiting',
        onClick: onOpenMoney,
      },
      {
        key: 'credit',
        label: 'GST credit on hold',
        value:
          metrics.has_gstr2b && metrics.credit_at_risk_inr !== undefined
            ? formatInr(metrics.credit_at_risk_inr)
            : 'Not checked yet',
        note: creditNote(metrics),
        onClick: () => onOpenFiling(1),
      },
    ];
  }

  const addFilesButton = (
    <Button
      label="Add bill or file"
      variant="secondary"
      icon={<Icon icon="upload" size="sm" />}
      onClick={() => fileRef.current?.click()}
    />
  );
  const askButton = !isChatOpen && (
    <Button
      label="Ask Lemon"
      variant="ghost"
      icon={<Icon icon={ChatBubbleLeftRightIcon} size="sm" />}
      onClick={onOpenChat}
    />
  );

  return (
    <Layout
      height="fill"
      contentWidth={960}
      padding={6}
      content={
        <LayoutContent role="main">
          <input
            ref={fileRef}
            type="file"
            multiple
            accept={ACCEPTED_UPLOAD_EXTENSIONS}
            hidden
            onChange={(e) => {
              const list = e.target.files ? Array.from(e.target.files) : [];
              e.target.value = '';
              if (list.length > 0) {
                onDropFiles(list);
              }
            }}
          />
          {!hasBooks ? (
            <VStack gap={6} vAlign="center" minHeight="100%">
              <EmptyState
                icon={<LemonMark size={40} />}
                title={`Welcome, ${inbox.brand_profile.brand_name || 'founder'}`}
                description="Add your supplier bills and your sales file. Lemon sorts them, works out your GST and tells you what needs a check."
                actions={
                  <HStack gap={2} wrap="wrap" hAlign="center">
                    <Button
                      label="Add your first bills"
                      variant="primary"
                      onClick={() => fileRef.current?.click()}
                    />
                    <Button
                      label="Connect Gmail or your store"
                      variant="secondary"
                      onClick={onOpenConnections}
                    />
                    {askButton}
                  </HStack>
                }
              />
            </VStack>
          ) : (
            <VStack gap={6}>
              <HStack hAlign="between" vAlign="start" wrap="wrap" gap={3}>
                <VStack gap={1}>
                  <Heading level={1}>
                    {pending > 0
                      ? `${pending} ${pending === 1 ? 'thing needs' : 'things need'} a check`
                      : 'Nothing needs a check'}
                  </Heading>
                  <Text color="secondary">
                    {(shown && dueSentence(shown, month)) || `Your books for ${month}.`}
                  </Text>
                </VStack>
                <HStack gap={2} wrap="wrap">
                  {askButton}
                  {addFilesButton}
                </HStack>
              </HStack>

              {nextItems.length > 0 && (
                <VStack gap={2}>
                  <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
                    <Heading level={3}>Do these next</Heading>
                    <Button
                      label={toCheck.length > SHOWN_ITEMS ? `See all ${toCheck.length}` : 'Open To-Do'}
                      variant="ghost"
                      size="sm"
                      onClick={() => onOpenTodo()}
                    />
                  </HStack>
                  <Card padding={0}>
                    <List hasDividers density="spacious">
                      {nextItems.map((item) => (
                        <ListItem
                          key={item.id}
                          label={<Text weight="semibold">{item.title}</Text>}
                          description={
                            <Text type="supporting" color="secondary">
                              {item.rupee_impact_label || plainText(item.plain_reason)}
                            </Text>
                          }
                          endContent={<Icon icon={ChevronRightIcon} size="sm" color="secondary" />}
                          onClick={() => onOpenTodo(item.id)}
                        />
                      ))}
                    </List>
                  </Card>
                  <HStack>
                    <Button
                      label="Start with the first one"
                      variant="primary"
                      onClick={() => onOpenTodo(nextItems[0].id)}
                    />
                  </HStack>
                </VStack>
              )}

              {error && <Banner status="error" collapsible={false} title={error} />}
              {!shown && !error && <RouteLoader label="Adding up this month…" />}

              {shown && (
                <>
                  <VStack gap={2}>
                    <Heading level={3}>Your money in {month}</Heading>
                    <Grid columns={{minWidth: 200, max: 3}} gap={3} align="stretch" width="100%">
                      {moneyCards(shown.current_metrics).map((card) => (
                        <ClickableCard
                          key={card.key}
                          label={`${card.label}: ${card.value}`}
                          padding={4}
                          height="100%"
                          onClick={card.onClick}>
                          <VStack gap={1}>
                            <Text type="supporting" color="secondary" weight="medium">
                              {card.label}
                            </Text>
                            <Heading level={4} type="display-3">
                              {card.value}
                            </Heading>
                            <Text type="supporting" color="secondary">
                              {card.note}
                            </Text>
                          </VStack>
                        </ClickableCard>
                      ))}
                    </Grid>
                  </VStack>

                  <Suspense fallback={<RouteLoader label="Loading the month…" />}>
                    <MonthlyCloseBar
                      closeBar={shown.close_bar}
                      isMainAction={nextItems.length === 0}
                      onSelectStep={onSelectCloseStep}
                    />
                  </Suspense>
                </>
              )}
            </VStack>
          )}
        </LayoutContent>
      }
    />
  );
}
