import { useId } from 'react'
import type { ApproachKey, TurningConfiguration, TurningRouteCount } from './api'
import { turningCount } from './turningPresentation'

const points: Record<ApproachKey, [number, number]> = { north: [150, 55], east: [245, 150], south: [150, 245], west: [55, 150] }
type Props = { configuration: TurningConfiguration; routes: TurningRouteCount[]; entry: ApproachKey; coverage: 'none' | 'partial' }

export function TurningDiagram({ configuration, routes, entry, coverage }: Props) {
  const id = useId().replace(/:/g, '')
  const visibleRoutes = configuration.config.routes.filter((route) => route.from_approach === entry)
  return <figure className="turning-diagram">
    <svg viewBox="0 0 300 300" role="img" aria-labelledby={`${id}-title ${id}-desc`}>
      <title id={`${id}-title`}>Turning routes entering from {entry}</title>
      <desc id={`${id}-desc`}>Operator-labelled junction schematic. Road labels and every displayed route and count are also provided in the adjacent tables. Positions are not geographically calibrated.</desc>
      <defs><marker id={`${id}-arrow`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="currentColor" /></marker></defs>
      <path className="turning-diagram__road" d="M120 35 H180 V120 H265 V180 H180 V265 H120 V180 H35 V120 H120Z" />
      {configuration.config.approaches.map((approach) => {
        const [x, y] = points[approach.key]
        return <g key={approach.key}><circle className={approach.key === entry ? 'turning-diagram__node turning-diagram__node--entry' : 'turning-diagram__node'} cx={x} cy={y} r="7" /><text x={x} y={approach.key === 'south' ? y + 24 : y - 15}>{approach.key}</text></g>
      })}
      {visibleRoutes.map((route, index) => {
        const [sx, sy] = points[route.from_approach]
        const [ex, ey] = points[route.to_approach]
        const count = routes.find((item) => item.from_approach === route.from_approach && item.to_approach === route.to_approach)?.observed_count ?? null
        return <g key={`${route.from_approach}:${route.to_approach}`}>
          <path d={`M${sx} ${sy} Q${150 + (index - 1) * 20} ${150 + (index - 1) * 20} ${ex} ${ey}`} fill="none" stroke="currentColor" strokeWidth="3" markerEnd={`url(#${id}-arrow)`} />
          <rect className="turning-diagram__label" x="105" y={112 + index * 25} width="90" height="22" rx="4" />
          <text x="150" y={127 + index * 25}>{route.turn}: {turningCount(coverage, count)}</text>
        </g>
      })}
    </svg>
    <figcaption>Operator labels · schematic only<br />Arrows show configured routes from {entry}.</figcaption>
  </figure>
}
