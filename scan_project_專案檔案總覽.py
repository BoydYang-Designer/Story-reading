import os
from collections import Counter
from datetime import datetime

# 要忽略的系統或套件資料夾（避免報告太長）
IGNORE_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', '.vscode', '.idea', 'dist', 'build'}
# 要忽略的檔案（包含這支腳本自己和產出的報告）
IGNORE_FILES = {'scan_project_專案檔案總覽.py', 'project_summary.txt', '.DS_Store', 'Thumbs.db'}
# 會計算程式碼行數的純文字副檔名
TEXT_EXTS = {'.py', '.js', '.html', '.css', '.json', '.md', '.txt', '.yml', '.yaml', '.xml', '.csv', '.bat', '.sh'}

def count_lines(filepath):
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            return sum(1 for _ in f)
    except Exception:
        return None

def format_size(size_bytes):
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"

def main():
    root_dir = os.path.dirname(os.path.abspath(__file__))
    output_path = os.path.join(root_dir, 'project_summary.txt')

    ext_counter = Counter()
    file_details = []
    tree_lines = []
    total_files = 0
    total_size = 0

    for current_root, dirs, files in os.walk(root_dir):
        # 過濾掉忽略的資料夾，並排序
        dirs[:] = sorted([d for d in dirs if d not in IGNORE_DIRS])
        files = sorted([f for f in files if f not in IGNORE_FILES])

        rel_root = os.path.relpath(current_root, root_dir)
        level = 0 if rel_root == '.' else rel_root.count(os.sep) + 1
        indent = '  ' * level

        folder_name = os.path.basename(root_dir) if rel_root == '.' else os.path.basename(current_root)
        tree_lines.append(f"{indent}📁 {folder_name}/")

        sub_indent = '  ' * (level + 1)
        for filename in files:
            filepath = os.path.join(current_root, filename)
            rel_path = os.path.relpath(filepath, root_dir)
            ext = os.path.splitext(filename)[1].lower() or '(無副檔名)'

            try:
                stat = os.stat(filepath)
                size = stat.st_size
                mtime = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d')
            except Exception:
                size = 0
                mtime = '未知'

            ext_counter[ext] += 1
            total_files += 1
            total_size += size

            lines_info = ""
            if ext in TEXT_EXTS:
                line_count = count_lines(filepath)
                if line_count is not None:
                    lines_info = f", {line_count} 行"

            size_str = format_size(size)
            tree_lines.append(f"{sub_indent}📄 {filename} ({size_str}{lines_info}, 修改於 {mtime})")
            file_details.append((rel_path, size, lines_info, mtime))

    # 寫入報告檔
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(f"=== 專案掃描報告 ===\n")
        f.write(f"掃描時間：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"總檔案數：{total_files} 個\n")
        f.write(f"總大小：{format_size(total_size)}\n\n")

        f.write("=== 檔案類型統計 ===\n")
        for ext, count in ext_counter.most_common():
            f.write(f"  {ext}: {count} 個\n")

        f.write("\n=== 目錄結構與檔案詳情 ===\n")
        f.write("\n".join(tree_lines))
        f.write("\n")

    print(f"掃描完成！共掃描 {total_files} 個檔案。")
    print(f"報告已儲存在：{output_path}")
    input("\n請按 Enter 鍵關閉視窗...")

if __name__ == '__main__':
    main()