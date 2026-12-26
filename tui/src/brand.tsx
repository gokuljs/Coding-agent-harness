import { colors } from "./display"

export const brandWidth = 8

export function Brand() {
  return <text width={brandWidth} height={1} flexShrink={0} fg={colors.paper} bg={colors.print} wrapMode="none">
    <b> CIPHER </b>
  </text>
}
