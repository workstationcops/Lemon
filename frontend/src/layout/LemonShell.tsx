import {useEffect, useRef, useState, type ReactNode} from 'react';
import {AppShell} from '@astryxdesign/core/AppShell';
import {Badge} from '@astryxdesign/core/Badge';
import {Divider} from '@astryxdesign/core/Divider';
import {Layout, LayoutContent, LayoutHeader, LayoutPanel} from '@astryxdesign/core/Layout';
import {ResizeHandle, useResizable} from '@astryxdesign/core/Resizable';
import {
  SideNav,
  SideNavHeading,
  SideNavItem,
  SideNavSection,
} from '@astryxdesign/core/SideNav';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {useMediaQuery} from '@astryxdesign/core/hooks';
import {
  BanknotesIcon,
  BuildingStorefrontIcon,
  ChatBubbleLeftRightIcon,
  CheckCircleIcon,
  Cog6ToothIcon,
  HomeIcon,
} from '@heroicons/react/24/outline';
import {
  BanknotesIcon as BanknotesSolidIcon,
  ChatBubbleLeftRightIcon as ChatSolidIcon,
  CheckCircleIcon as CheckSolidIcon,
  Cog6ToothIcon as CogSolidIcon,
  HomeIcon as HomeSolidIcon,
} from '@heroicons/react/24/solid';
import {LemonMark} from '../components/LemonMark';
import type {BrandProfile, NavDestination} from '../lib/types';

interface LemonShellProps {
  activeNav: NavDestination;
  pendingCount: number;
  profile: BrandProfile;
  activeReturnPeriod: string;
  periodOptions: Array<{value: string; label: string; description: string}>;
  companiesCount: number;
  activeGstinsCount: number;
  banner?: ReactNode;
  /** Ask Lemon at the side of the page; null when it is closed. */
  chatPanel: ReactNode;
  onSelectNav: (dest: NavDestination) => void;
  onToggleChat: () => void;
  onChangeReturnPeriod: (period: string) => void;
  onOpenCompanySwitcher: () => void;
  /** The page on screen belongs to the chosen month. */
  needsMonth: boolean;
  /** Where the page begins in the window. Popups open there, over the page title. */
  onMovePage: (corner: {top: number; start: number}) => void;
  children: ReactNode;
}

/** In a small window a page can begin with a link back, so popups open next to the logo. */
const POPUP_LINE = 62;
const LOGO_WIDTH = 180;

/** "Kora Threads Pvt. Ltd." -> "Kora Threads". The menu is too narrow for the legal ending. */
function shortName(brandName: string): string {
  return brandName
    .replace(/[\s,]+(private limited|pvt\.?\s*ltd\.?|limited|ltd\.?|llp)\s*$/i, '')
    .trim();
}

export function LemonShell({
  activeNav,
  pendingCount,
  profile,
  activeReturnPeriod,
  periodOptions,
  companiesCount,
  activeGstinsCount,
  banner,
  chatPanel,
  onSelectNav,
  onToggleChat,
  onChangeReturnPeriod,
  onOpenCompanySwitcher,
  needsMonth,
  onMovePage,
  children,
}: LemonShellProps) {
  const isSmall = useMediaQuery('(max-width: 767px)');
  const [isMenuFolded, setIsMenuFolded] = useState(false);
  const pageRef = useRef<HTMLDivElement>(null);
  const movePage = useRef(onMovePage);
  movePage.current = onMovePage;
  const chatWidth = useResizable({
    defaultSize: 400,
    minSize: 340,
    maxSize: 640,
    autoSaveId: 'lemon-chat-panel',
  });

  useEffect(() => {
    const page = pageRef.current;
    if (!page) {
      return undefined;
    }
    const watcher = new ResizeObserver(() => {
      const box = page.getBoundingClientRect();
      const isBesideLogo = isSmall && box.width > 640;
      movePage.current({
        top: Math.max(0, Math.round(box.top) - (isBesideLogo ? POPUP_LINE : 0)),
        start: isBesideLogo ? LOGO_WIDTH : Math.round(box.left),
      });
    });
    watcher.observe(page);
    return () => watcher.disconnect();
  }, [isSmall]);

  const monthPicker = (isLabelHidden: boolean) => (
    <Selector
      label="Month"
      isLabelHidden={isLabelHidden}
      size="sm"
      variant="ghost"
      options={periodOptions}
      value={activeReturnPeriod}
      onChange={(value) => value && onChangeReturnPeriod(value)}
    />
  );
  // The month has one place: the menu, or the top of the page when the menu does not show it.
  const isMonthOnPage = (isSmall || isMenuFolded) && needsMonth;

  return (
    <AppShell
      contentPadding={0}
      variant="elevated"
      banner={banner}
      mobileNav={{hasToggle: true}}
      sideNav={
        <SideNav
          collapsible={{isCollapsed: isMenuFolded, onCollapsedChange: setIsMenuFolded}}
          resizable={{defaultWidth: 256, minWidth: 220, maxWidth: 320}}
          header={
            <SideNavHeading
              heading="Lemon"
              subheading="Calm D2C Books & Tax"
              icon={<LemonMark size={32} />}
              headingHref="#home"
            />
          }
          footer={
            <SideNavSection title="Your Brand" isHeaderHidden>
              <SideNavItem
                label={shortName(profile.brand_name) || 'Set up brand'}
                icon={BuildingStorefrontIcon}
                endContent={
                  <HStack gap={1.5} vAlign="center">
                    {(companiesCount > 1 || activeGstinsCount > 1) && (
                      <Badge
                        label={String(companiesCount > 1 ? companiesCount : activeGstinsCount)}
                        variant="neutral"
                      />
                    )}
                    <StatusDot
                      variant={profile.brand_gstin ? 'success' : 'neutral'}
                      label={profile.brand_state}
                    />
                  </HStack>
                }
                onClick={(e) => {
                  e.preventDefault();
                  onOpenCompanySwitcher();
                }}
              />
            </SideNavSection>
          }>
          <SideNavSection title="Workspace" isHeaderHidden>
            <SideNavItem
              label="Home"
              icon={HomeIcon}
              selectedIcon={HomeSolidIcon}
              isSelected={activeNav === 'home'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('home');
              }}
            />
            <SideNavItem
              label="To-Do"
              icon={CheckCircleIcon}
              selectedIcon={CheckSolidIcon}
              isSelected={activeNav === 'todo'}
              endContent={
                pendingCount > 0 ? (
                  <Badge
                    label={String(pendingCount)}
                    variant={pendingCount > 0 ? 'warning' : 'neutral'}
                  />
                ) : undefined
              }
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('todo');
              }}
            />
            <SideNavItem
              label="Money & Tax"
              icon={BanknotesIcon}
              selectedIcon={BanknotesSolidIcon}
              isSelected={activeNav === 'money'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('money');
              }}
            />
          </SideNavSection>
          {!isMenuFolded && !isSmall && (
            <SideNavSection title="Filing Month" isHeaderHidden>
              <VStack paddingInline={2} paddingBlock={1}>
                {monthPicker(false)}
              </VStack>
            </SideNavSection>
          )}
          <Divider />
          <SideNavSection title="Help and settings" isHeaderHidden>
            <SideNavItem
              label="Ask Lemon"
              icon={ChatBubbleLeftRightIcon}
              selectedIcon={ChatSolidIcon}
              isSelected={activeNav === 'ask'}
              onClick={(e) => {
                e.preventDefault();
                onToggleChat();
              }}
            />
            <SideNavItem
              label="Setup"
              icon={Cog6ToothIcon}
              selectedIcon={CogSolidIcon}
              isSelected={activeNav === 'setup'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('setup');
              }}
            />
          </SideNavSection>
        </SideNav>
      }>
      <Layout
        ref={pageRef}
        height="fill"
        padding={0}
        header={
          isMonthOnPage ? (
            <LayoutHeader hasDivider padding={2}>
              <HStack hAlign="end">{monthPicker(true)}</HStack>
            </LayoutHeader>
          ) : undefined
        }
        content={
          <LayoutContent padding={0} isScrollable={false}>
            {children}
          </LayoutContent>
        }
        end={
          chatPanel ? (
            <>
              <ResizeHandle
                direction="horizontal"
                isReversed
                hasDivider
                resizable={chatWidth}
                label="Resize Ask Lemon"
              />
              <LayoutPanel
                resizable={chatWidth}
                padding={0}
                isScrollable={false}
                role="complementary"
                label="Ask Lemon">
                {chatPanel}
              </LayoutPanel>
            </>
          ) : undefined
        }
      />
    </AppShell>
  );
}
