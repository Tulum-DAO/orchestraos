/**
 * The cards a seat posted during a reply's turn (the server's `cards`, card chip part 2): one answerable chip
 * each, under the reply. The ids come from the server, so the chat shows the card even when the words never
 * named it. Only that turn's cards ever arrive here, never the seat's backlog.
 */
import CardChip from './CardChip';
import type { Skin } from './Message';

export default function TurnCards({ ids, skin = 'bubbles' }: { ids?: string[]; skin?: Skin }) {
  if (!ids || !ids.length) return null;
  return (
    <div className="turn-cards flex flex-wrap gap-1.5 mt-1.5" data-turn-cards>
      {ids.map((id) => <CardChip key={id} id={id} skin={skin} />)}
    </div>
  );
}
