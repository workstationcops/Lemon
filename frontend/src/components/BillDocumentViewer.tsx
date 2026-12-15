import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';

interface BillDocumentViewerProps {
  billId: string;
  filename?: string;
  hasDocument?: boolean;
  rawExcerpt?: string;
}

export function BillDocumentViewer({
  billId,
  filename = '',
  hasDocument = false,
  rawExcerpt = '',
}: BillDocumentViewerProps) {
  const cleanId = billId.trim();
  const lowerFn = filename.toLowerCase();
  const isImage = /\.(png|jpe?g|webp)$/.test(lowerFn);
  const docUrl = cleanId ? `/api/v1/workspace/bills/${encodeURIComponent(cleanId)}/document` : '';

  if (hasDocument && docUrl) {
    return (
      <Card padding={3} variant="muted">
        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <Text type="supporting" weight="medium">
              {filename || 'Original invoice file'}
            </Text>
            <Button
              label="Open full file"
              variant="secondary"
              size="sm"
              href={docUrl}
              target="_blank"
              rel="noopener noreferrer"
            />
          </HStack>
          {isImage ? (
            <img
              src={docUrl}
              alt={filename || cleanId}
              className="lemon-doc-img"
            />
          ) : (
            <iframe
              src={docUrl}
              title={filename || cleanId}
              className="lemon-doc-frame"
            />
          )}
        </VStack>
      </Card>
    );
  }

  if (rawExcerpt.trim()) {
    return (
      <Collapsible
        defaultIsOpen={false}
        trigger={
          <Text type="supporting" color="secondary" weight="medium">
            Text extracted from bill
          </Text>
        }>
        <Card padding={3} variant="muted">
          <Text type="supporting" color="secondary">
            {rawExcerpt}
          </Text>
        </Card>
      </Collapsible>
    );
  }

  return null;
}
