"use client";

import { IconX } from "@tabler/icons-react";
import { useEffect, useId, useRef, type ReactNode } from "react";

interface DialogProps {
  open: boolean;
  title: string;
  onDismiss(): void;
  wide?: boolean;
  children: ReactNode;
}

export function Dialog({ open, title, onDismiss, wide = false, children }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const titleId = useId();

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) dialog.showModal();
      close.current?.focus();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open, title]);

  return (
    <dialog ref={ref} className={wide ? "dialog wide" : "dialog"} aria-labelledby={titleId}
      onCancel={event => { event.preventDefault(); onDismiss(); }}
      onClick={event => { if (event.target === event.currentTarget) onDismiss(); }}>
      <header className="dialog-header">
        <h2 id={titleId}>{title}</h2>
        <button ref={close} className="icon-button" type="button" aria-label="Close dialog" onClick={onDismiss}>
          <IconX size={22} aria-hidden="true" />
        </button>
      </header>
      {children}
    </dialog>
  );
}
