/**
 * Request id for owner_send / owner_interject.
 *
 * The server deduplicates by request_id, so a retry of the very same message must reuse the
 * id the first attempt used. Otherwise a lost response followed by a retry would send the same
 * words to the contact twice. A new command or edited text is a new message and gets a new id.
 */
export interface OwnerSendAttempt {
  command: string;
  text: string;
  id: string;
}

export function ownerSendRequestId(command: string, text: string, previous: OwnerSendAttempt | null): string {
  if (previous && previous.command === command && previous.text === text) return previous.id;
  return crypto.randomUUID();
}
