// Suggestions only. Do not infer units from values or time direction from row order.
const aliases = {
  group: ["site","group","department","location","region","facility","store","team"],
  period: ["period","phase","time","stage","year","date","month"],
  numerator: ["units","output","items","sales","events","count","cases","orders"],
  denominator: ["hours","exposure","person hours","days","population","visits","distance"],
};

export function suggestColumns(columns:string[], rows:string[][]) {
  const suggested:Record<string,string> = {};
  for(const [role,names] of Object.entries(aliases)) {
    const matches = columns.filter(name=>names.includes(name.toLowerCase().trim().replace(/[_-]/g," ")));
    if(matches.length!==1) return null;
    suggested[role]=matches[0];
  }
  const periodIndex=columns.indexOf(suggested.period);
  const values=[...new Set(rows.map(row=>row[periodIndex]))];
  if(values.length!==2 || values.some(value=>!value)) return null;
  for(const [original,later] of [["before","after"],["pre","post"],["baseline","follow-up"]]) {
    const baseline=values.find(v=>v.toLowerCase()===original);
    const comparison=values.find(v=>v.toLowerCase()===later);
    if(baseline && comparison) Object.assign(suggested,{baseline,comparison});
  }
  return {...suggested, numerator_unit:suggested.numerator, denominator_unit:suggested.denominator} as Record<string,string>;
}
