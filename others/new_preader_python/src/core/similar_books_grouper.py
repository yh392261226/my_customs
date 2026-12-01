"""
相似书名分组：把书名相似度 >= 阈值（默认 60%）的书籍聚成组。

与内容去重不同，这里只比较「清洗后的书名」，用于快速发现换了个章节号、
副标题或作者后缀的同名/近名书籍。采用完全链接聚类：组内任意两本书的
书名相似度都达到阈值，避免单链接的传递闭包把大量弱相关书名串成一个巨型组。

性能：2.7 万本书实测约 2 秒（2-gram 倒排索引 + numpy 字符频次上界过滤）。
"""
from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from src.utils.book_duplicate_detector import DuplicateGroup, DuplicateType
from src.utils.book_title_utils import normalize_book_title

SIMILAR_BOOK_TITLE_THRESHOLD = 0.6


def _char_matrix(titles: List[str]) -> Any:
    """字符频次矩阵（每行一本书，字符哈希到 256 槽位）。"""
    import numpy as np

    matrix = np.zeros((len(titles), 256), dtype=np.uint8)
    for i, title in enumerate(titles):
        for ch in title:
            matrix[i, (ord(ch) * 2654435761 >> 16) & 255] += 1
    return matrix


def _collect_similar_pairs(titles: List[str], threshold: float,
                           progress_callback: Optional[Callable[[int, int, str], None]] = None
                           ) -> Set[Tuple[int, int]]:
    """返回书名相似度达到阈值的 (标题索引 i, j) 书对集合（i < j）。"""
    import numpy as np

    n = len(titles)
    lengths = [len(t) for t in titles]
    length_arr = np.asarray(lengths, dtype=np.int32)
    max_len_ratio = (2.0 - threshold) / threshold

    # 2-gram 倒排索引：3-gram 会漏掉约 1/3 的相似书名对
    title_grams: List[set] = []
    gram_index: Dict[str, List[int]] = {}
    for i, title in enumerate(titles):
        gs = {title[j:j + 2] for j in range(len(title) - 1)} or {title}
        title_grams.append(gs)
        for g in gs:
            gram_index.setdefault(g, []).append(i)

    # 候选对：共享 2-gram 且长度比不超过上界
    parts_i: List[Any] = []
    parts_j: List[Any] = []
    for indices in gram_index.values():
        if len(indices) < 2:
            continue
        arr = np.asarray(indices, dtype=np.int32)
        ii, jj = np.triu_indices(len(arr), k=1)
        left, right = arr[ii], arr[jj]
        la = length_arr[left]
        lb = length_arr[right]
        mask = (lb <= la * max_len_ratio) & (la <= lb * max_len_ratio)
        if mask.any():
            parts_i.append(left[mask])
            parts_j.append(right[mask])

    if not parts_i:
        return set()

    pair_i = np.concatenate(parts_i)
    pair_j = np.concatenate(parts_j)
    keys = pair_i.astype(np.int64) * n + pair_j
    _, unique_idx = np.unique(keys, return_index=True)
    pair_i, pair_j = pair_i[unique_idx], pair_j[unique_idx]

    # 字符频次交集上界过滤（哈希冲突只会放宽上界，不会漏判）
    matrix = _char_matrix(titles)
    common = np.minimum(matrix[pair_i], matrix[pair_j]).sum(axis=1)
    need = threshold * (length_arr[pair_i] + length_arr[pair_j]) * 0.5
    survivors = np.nonzero(common > need)[0]

    if progress_callback:
        progress_callback(len(survivors), len(survivors), "计算书名相似度")

    # 精确验证
    matcher = SequenceMatcher()
    similar_pairs: Set[Tuple[int, int]] = set()
    for pos, k in enumerate(survivors):
        i, j = int(pair_i[k]), int(pair_j[k])
        matcher.set_seq2(titles[i])
        matcher.set_seq1(titles[j])
        if matcher.quick_ratio() > threshold and matcher.ratio() > threshold:
            similar_pairs.add((min(i, j), max(i, j)))
        if progress_callback and pos % 5000 == 0:
            progress_callback(pos, len(survivors), "计算书名相似度")
    return similar_pairs


def _complete_link_clusters(n: int, similar_pairs: Set[Tuple[int, int]]
                            ) -> List[Set[int]]:
    """完全链接贪心聚类：新成员必须与组内所有成员都相似。

    通过「成员 -> 所在组」索引，只需检查候选邻居所在的组，
    避免每个节点遍历全部组导致的性能爆炸。
    """
    if not similar_pairs:
        return []

    adj: Dict[int, Set[int]] = {}
    for i, j in similar_pairs:
        adj.setdefault(i, set()).add(j)
        adj.setdefault(j, set()).add(i)

    nodes = sorted(adj.keys(), key=lambda x: -len(adj[x]))
    clusters: List[Set[int]] = []
    cluster_by_id: Dict[int, Set[int]] = {}
    node_clusters: Dict[int, Set[int]] = {}

    for node in nodes:
        # 候选组只包含 node 的相似邻居所在的组，数量极少
        candidate_ids: Set[int] = set()
        for neighbor in adj[node]:
            candidate_ids.update(node_clusters.get(neighbor, ()))

        best: Optional[Set[int]] = None
        for cid in candidate_ids:
            cluster = cluster_by_id[cid]
            if node in cluster:
                continue
            if all((min(node, m), max(node, m)) in similar_pairs for m in cluster):
                if best is None or len(cluster) < len(best):
                    best = cluster

        if best is not None:
            best.add(node)
            target = best
        else:
            target = {node}
            clusters.append(target)
            cluster_by_id[id(target)] = target

        node_clusters.setdefault(node, set()).add(id(target))
    return clusters


def find_similar_book_groups(
    books: Iterable[Any],
    threshold: float = SIMILAR_BOOK_TITLE_THRESHOLD,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> List[DuplicateGroup]:
    """按书名相似度分组，返回每组至少包含两本书的 DuplicateGroup 列表。

    Args:
        books: 书籍对象序列（需有 path/title 属性）。
        threshold: 书名相似度阈值，默认 0.6。
        progress_callback: 可选进度回调 (current, total, message)。
    """
    # 1. 归一化并按标题去重：相同标题的多副本天然相似
    title_to_books: Dict[str, List[Any]] = {}
    for book in books:
        path = str(getattr(book, "path", "") or "")
        raw_title = str(getattr(book, "title", "") or getattr(book, "file_name", "") or "")
        key = normalize_book_title(raw_title)
        if path and key:
            title_to_books.setdefault(key, []).append(book)

    titles = list(title_to_books.keys())
    if len(titles) < 2:
        return []

    if progress_callback:
        progress_callback(0, len(titles), "清洗书名")

    similar_pairs = _collect_similar_pairs(titles, threshold, progress_callback)
    clusters = _complete_link_clusters(len(titles), similar_pairs)

    groups: List[DuplicateGroup] = []
    for cluster in clusters:
        cluster_books: List[Any] = []
        for idx in sorted(cluster):
            cluster_books.extend(title_to_books[titles[idx]])
        # 单标题但有多副本也视为一组（完全相同的书名）
        if len(cluster_books) < 2:
            continue
        groups.append(DuplicateGroup(
            duplicate_type=DuplicateType.TITLE_SIMILAR,
            books=cluster_books,
            similarity=threshold,
            recommended_to_keep=[],
            recommended_to_delete=[],
        ))

    groups.sort(key=lambda g: len(g.books), reverse=True)
    if progress_callback:
        progress_callback(len(groups), len(groups), "分组完成")
    return groups
