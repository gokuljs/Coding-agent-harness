import { colors } from "./display"

export function Brand() {
  return <text width={8} height={1} flexShrink={0} fg={colors.paper} bg={colors.print} wrapMode="none">
    <b> CIPHER </b>
  </text>
}
