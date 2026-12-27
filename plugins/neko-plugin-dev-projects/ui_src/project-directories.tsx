import { useState } from "react";
import { FolderPlus, X } from "lucide-react";
import { DialogClose, ModalDialog, SheetHandle } from "@neko/host-ui";
import type { Project, ProjectChange } from "./projects-client";
import { Notice } from "./project-shared";

export function Directories({ paths, change, disabled }: {
  paths: string[]; change: (paths: string[]) => void; disabled: boolean;
}) {
  const remove = (index: number) => paths.filter((_, i) => i !== index);
  return <div className="pr-directories">
    {paths.length > 0 && <small>填写运行 Neko 的电脑上的完整路径。首个目录默认使用，也可以选择其中的子仓库。</small>}
    {paths.map((path, index) => <div className="pr-directory" key={index}>
      <input type="text" aria-label={`工作目录 ${index + 1}`} placeholder="/Users/me/Projects"
        value={path} disabled={disabled} required pattern=".*\S.*" spellCheck={false}
        onChange={e => change(paths.map((item, i) => index === i ? e.target.value : item))} />
      {index === 0 ? <small>默认</small> :
        <button type="button" disabled={disabled} onClick={() => change([path, ...remove(index)])}>设为默认</button>}
      <button type="button" aria-label={`移除目录 ${index + 1}`} disabled={disabled}
        onClick={() => change(remove(index))}><X aria-hidden /></button>
    </div>)}
    <button type="button" disabled={disabled || paths.length >= 16} onClick={() => change([...paths, ""])}>
      <FolderPlus aria-hidden />添加工作目录{!paths.length && "（可选）"}
    </button>
  </div>;
}

export function DirectoryDialog({ project, busy, error, update, close }: {
  project: Project; busy: boolean; error: string; update: (change: ProjectChange) => Promise<boolean>; close: () => void;
}) {
  const [original] = useState(project.workdirs ?? []);
  const [paths, setPaths] = useState(original);
  const conflict = JSON.stringify(original) !== JSON.stringify(project.workdirs ?? []);
  return <ModalDialog className="pr-sheet" sheet aria-label="工作目录" onDismiss={close}>
    <header data-sheet-header><SheetHandle /><h2>工作目录</h2><DialogClose /></header>
    <form onSubmit={async event => {
      event.preventDefault();
      if (!busy && !conflict && await update({ workdirs: paths })) close();
    }}>
      <Directories paths={paths} change={setPaths} disabled={busy} />
      <small>更改只影响新任务。移除目录不会删除文件或停止已有任务。</small>
      {conflict ? <Notice text="工作目录已更改，请关闭后重新打开。" /> : error && <Notice text={error} />}
      <button className="pr-primary" disabled={busy || conflict || JSON.stringify(original) === JSON.stringify(paths)}>
        保存目录
      </button>
    </form>
  </ModalDialog>;
}
