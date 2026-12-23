import type {ReactNode} from 'react';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {Layout, LayoutContent} from '@astryxdesign/core/Layout';
import {VStack} from '@astryxdesign/core/Stack';

interface AppDialogProps {
  title: string;
  subtitle?: string;
  isOpen: boolean;
  onClose: () => void;
  width: number;
  purpose?: 'form';
  children: ReactNode;
}

/** Lemon's dialog: the title stays on screen, lined up with the content that scrolls below it. */
export function AppDialog({
  title,
  subtitle,
  isOpen,
  onClose,
  width,
  purpose,
  children,
}: AppDialogProps) {
  function handleOpenChange(open: boolean) {
    if (!open) {
      onClose();
    }
  }

  return (
    <Dialog
      isOpen={isOpen}
      onOpenChange={handleOpenChange}
      width={width}
      padding={5}
      purpose={purpose}>
      <Layout
        header={
          <DialogHeader title={title} subtitle={subtitle} onOpenChange={handleOpenChange} />
        }
        content={
          <LayoutContent>
            <VStack gap={4}>{children}</VStack>
          </LayoutContent>
        }
      />
    </Dialog>
  );
}
