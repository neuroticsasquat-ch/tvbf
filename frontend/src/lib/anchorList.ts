/** Split a list of names into the pieces "Because you liked X, Y and Z" needs
 * (NEU-3033): each name, and the separator that precedes it.
 *
 * No Oxford comma, to match the wording the user chose. Returned as pairs
 * rather than a joined string because each name renders as its own link. */
export function anchorList<T>(items: readonly T[]): { item: T; separator: string }[] {
  return items.map((item, index) => ({
    item,
    separator: index === 0 ? "" : index === items.length - 1 ? " and " : ", ",
  }));
}
