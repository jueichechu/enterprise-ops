"use client";

import { IconChevronRight } from "@tabler/icons-react";
import { useState, type ReactNode } from "react";
import { Dialog } from "./dialog";

type RecordRow = { name: string; cells: ReactNode[]; detail: string };

export function Records({ headers, rows }: { headers: string[]; rows: RecordRow[] }) {
  const [current, setCurrent] = useState<RecordRow>();
  return <>
    <div className="records">
      <div className="record-row record-head" aria-hidden="true">
        {headers.map(text => <span key={text}>{text}</span>)}
      </div>
      {rows.map(row => <button type="button" className="record-row" key={row.name}
        onClick={() => setCurrent(row)} aria-haspopup="dialog">
        {row.cells.map((cell, index) => <span key={headers[index]}><span className="sr-only">{headers[index]} </span>{cell}</span>)}
        <IconChevronRight size={16} />
      </button>)}
    </div>
    <Dialog open={!!current} title={current?.name ?? ""} onDismiss={() => setCurrent(undefined)}>
      <div className="dialog-body">
        <p>{current?.detail}</p>
        <div className="dialog-actions"><button type="button" className="button secondary" onClick={() => setCurrent(undefined)}>Close</button></div>
      </div>
    </Dialog>
  </>;
}
