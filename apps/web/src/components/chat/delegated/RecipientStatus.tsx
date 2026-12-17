import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import type { Submit } from "./DraftCard";
import { displayPeer, type pendingDeliveries } from "./sessionState";
import { actions, button, plain } from "./delegatedStyles";
import styles from "./delegated.module.css";

export function RecipientStatus({ contacts }: Pick<DelegatedSnapshot, "contacts">) {
  const t = useTranslations("delegatedChat.recipientStatus");
  if (!contacts?.some((peer) => peer.delivery_status || peer.sending || peer.pending_delivery)) return null;
  return <span className="grid min-w-0 gap-1 text-xs text-muted" role="list" aria-label={t("title")}>
    {contacts.map((peer) => {
      const status = peer.pending_delivery ? "unknown" : peer.delivery_status ?? (peer.sending ? "dispatching" : undefined);
      return <span key={peer.binding_ref} data-recipient-status={peer.binding_ref} role="listitem"
        className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-2">
        <span className={plain}>{displayPeer({ contacts }, peer)}</span>
        {status && <span className={status === "unknown" ? "font-semibold text-txt" : status === "failed_before_accept" ? "text-red" : ""}>{t(status)}</span>}
      </span>;
    })}
  </span>;
}

export function VerifyDeliveries({ snapshot, deliveries, pending, submit }: {
  snapshot: DelegatedSnapshot; deliveries: ReturnType<typeof pendingDeliveries>; pending: boolean; submit: Submit;
}) {
  const t = useTranslations("delegatedChat");
  return <div className="grid min-w-0 gap-2">
    {deliveries.map(({ peer, delivery }) => {
      const name = displayPeer(snapshot, peer);
      const verify = (verification: "sent" | "not_sent") => submit({ action: "verify_delivery", verification,
        send_key: delivery.send_key, ...(snapshot.contacts ? { recipient_ref: peer.binding_ref } : {}) });
      return <section key={delivery.send_key} data-verify-recipient={peer.binding_ref} aria-busy={pending}
        className={`${styles.verify} grid min-w-0 gap-2 rounded-lg p-3`} aria-label={`${t("verifyDelivery")} · ${name}`}>
        <h3 className={`${plain} text-sm font-medium text-txt`}>{t("verifyDelivery")} · {name} · {peer.account_label}</h3>
        <p className="text-xs text-muted">{t("verifyDeliveryHelp")}</p>
        <p data-delivery-body className={`${plain} text-sm text-txt`}>{delivery.text}</p>
        <div className={actions}>
          <button type="button" className={button} disabled={pending} onClick={() => void verify("sent")}>{t("verifiedSent")}</button>
          <button type="button" className={button} disabled={pending} onClick={() => void verify("not_sent")}>{t("verifiedNotSent")}</button>
        </div>
      </section>;
    })}
  </div>;
}
