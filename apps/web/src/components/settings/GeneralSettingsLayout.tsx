import type { ReactNode } from "react";
import styles from "./GeneralSettingsLayout.module.css";

export function SettingsGroup({
  id, title, description, children, subsection = false,
}: {
  id: string;
  title: string;
  description?: ReactNode;
  children: ReactNode;
  subsection?: boolean;
}) {
  const Heading = subsection ? "h4" : "h3";
  return (
    <section id={id} aria-labelledby={`${id}-title`} className={subsection ? styles.subgroup : styles.group}>
      <Heading id={`${id}-title`} className={styles.groupTitle}>{title}</Heading>
      {description && <p className={styles.description}>{description}</p>}
      {children}
    </section>
  );
}

export function SettingsCard({ children }: { children: ReactNode }) {
  return <div className={styles.card}>{children}</div>;
}

export function SettingsRow({
  label, description, descriptionId, children,
}: {
  label: ReactNode;
  description?: ReactNode;
  descriptionId?: string;
  children: ReactNode;
}) {
  return (
    <div className={styles.row}>
      <div className={styles.copy}>
        <div className={styles.label}>{label}</div>
        {description && <p id={descriptionId} className={styles.description}>{description}</p>}
      </div>
      <div className={styles.control}>{children}</div>
    </div>
  );
}

export function SettingsSwitchRow({
  id, label, description, checked, disabled, onChange, statusId, children,
}: {
  id: string;
  label: string;
  description?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
  statusId?: string;
  children?: ReactNode;
}) {
  const helpId = description ? `${id}-help` : undefined;
  const describedBy = [helpId, statusId].filter(Boolean).join(" ");
  return (
    <SettingsRow label={<label htmlFor={id}>{label}</label>} description={description} descriptionId={helpId}>
      <input
        id={id}
        type="checkbox"
        role="switch"
        className={styles.switch}
        checked={checked}
        disabled={disabled}
        aria-describedby={describedBy || undefined}
        onChange={(event) => onChange(event.currentTarget.checked)}
      />
      {children}
    </SettingsRow>
  );
}
